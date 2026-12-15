"""Transcript editor with a stand-in model: nobody gets raw text, restart, refusals, retries, the
spend limit, deletion and late packets during an edit, shares, checks of the edits, the Haiku adapter."""
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rt_server import api
from rt_server.config import settings
from rt_server.editor import service
from rt_server.editor.guard import check
from rt_server.editor.model import Answer, Dropped, Trouble

KEY = "b" * 40
OWNER, ANNA = 1001, 2002
A = "anna@example.com"

APPLY = """#!{py}
import json, sys
from pathlib import Path
d = Path(sys.argv[1]); cur = json.loads((d / "transcript.json").read_text())
if not cur.get("edited"):
    (d / "transcript_raw.json").write_text(json.dumps(cur))
raw = json.loads((d / "transcript_raw.json").read_text()); e = {{x["i"]: x["text"] for x in json.loads(Path(sys.argv[2]).read_text())}}
u = [{{**x, "text": e.get(i, x["text"]), "orig_i": i}} for i, x in enumerate(raw["utterances"])]
u = [x for x in u if x["text"]]
(d / "transcript.json").write_text(json.dumps({{**raw, "edited": True, "utterances": u}}))
(d / "transcript.txt").write_text("\\n".join(x["text"] for x in u))
"""


class Fake:
    name = "fake"

    def __init__(self, *script):
        self.script, self.parts = list(script), []

    def edit(self, part, dropped):
        self.parts.append(part)
        x = self.script.pop(0) if self.script else None
        if callable(x):
            x = x(part)
        if isinstance(x, Exception):
            raise x
        if x:
            return x
        return Answer("ok", [{"i": i, "text": f"рядок {i} виправлено"} for i in range(part.lo, part.hi + 1)], {"out": 10}, 0.001)


@pytest.fixture
def box(tmp_path, monkeypatch):
    from rt_server.housekeeping import Housekeeper
    from rt_server.jobs import JobStore, Worker
    from rt_server.recordings import RecordingStore
    from rt_server.users import UserStore
    apply = tmp_path / "apply"
    apply.write_text(APPLY.format(py=sys.executable))
    apply.chmod(0o755)
    for k, v in {"data_dir": tmp_path / "data", "bot_key": KEY, "bot_admins": (OWNER,), "apply_cmd": str(apply),
                 "editors": ("haiku",), "anthropic_key": "test", "editor_monthly_usd": 0.0}.items():
        monkeypatch.setattr(settings, k, v)
    b = Box()
    b.mp = monkeypatch
    b.jobs = JobStore(settings.db_path)
    b.recs = RecordingStore(settings.db_path, settings.recordings_dir)
    b.users = UserStore(settings.users_db_path)
    b.worker = Worker(b.jobs)
    b.hk = Housekeeper(b.jobs, b.worker, b.recs, b.users)
    b.start()
    b.users.request_signup(ANNA, A, "Anna")
    b.users.approve(ANNA)
    return b


class Box:
    def start(self):
        for k, v in {"store": self.jobs, "recs": self.recs, "users": self.users, "worker": self.worker, "housekeeper": self.hk}.items():
            self.mp.setattr(api, k, v)
        self.http = TestClient(api.create_app(mount_mcp=False), base_url="http://127.0.0.1", client=("127.0.0.1", 1))
        self.ed = self.hk.editor
        if self.ed:
            self.ed.pauses = (0, 0)
            self.ed.models = [Fake()]

    def model(self, *script):
        self.ed.models = [Fake(*script)]
        return self.ed.models[0]

    def call(self, method, path, tg=ANNA, **kw):
        r = self.http.request(method, "/bot" + path, headers={"X-RT-Bot-Key": KEY, "X-RT-Telegram": str(tg)}, **kw)
        return r.status_code, (r.json() if "json" in r.headers["content-type"] else r.text)

    def rec(self, lines=3, words=2, tick=True):
        """A recording whose recognition has just finished."""
        r = self.recs.create_upload(A, "Розмова")
        j = self.jobs.create(Path("/x"), "x.mka", {}, user=A)
        self.recs.transition(r["id"], "uploading", "queued", job_id=j["id"], duration=5)
        self.recognise(j["id"], lines, words)
        if tick:
            self.hk.tick()
        return r["id"]

    def recognise(self, jid, lines=3, words=2, tag="рядок"):
        out = Path(self.jobs.get(jid)["out_dir"])
        u = [{"speaker": "Спікер 1", "start": i, "end": i + 1, "lang": "uk", "text": f"{tag} {i}" + " слово" * (words - 2)} for i in range(lines)]
        (out / "transcript.json").write_text(json.dumps({"utterances": u}))
        (out / "transcript.txt").write_text("СИРИЙ")
        (out / "edit_rules.md").write_text("RULES Output ONLY a JSON array ...")
        self.jobs.update(jid, status="done", finished=time.time())

    def out(self, rid):
        return Path(self.jobs.get(self.recs.get(rid)["job_id"])["out_dir"])

    def status(self, rid):
        return self.call("GET", f"/recordings/{rid}")[1]["status"]

    def text(self, rid):
        return self.call("GET", f"/recordings/{rid}/transcript")

    def events(self):
        ev = self.recs.due_events()
        self.recs.ack_events([e["id"] for e in ev])
        return [e["event"] if e["event"] != "editor_problem" else e["data"]["reason"] for e in ev]


def test_raw_text_never_gets_out(box):
    rid = box.rec(tick=False)
    tok = {"Authorization": "Bearer " + box.http.post("/auth/login", json={
        "user": A, "password": box.users.new_password(A)}).json()["access_token"]}

    def closed(status):
        assert box.status(rid) == status
        assert box.text(rid) == (409, {"detail": "not_ready"})
        assert box.http.get(f"/recordings/{rid}", headers=tok).json()["status"] == status
        for f in ("md", "txt", "srt", "json"):
            assert box.http.get(f"/recordings/{rid}/transcript?format={f}", headers=tok).status_code == 409
    closed("editing")  # recognised, the housekeeper has not seen it yet
    assert box.call("POST", f"/recordings/{rid}/share", json={"email": "bob@example.com"})[1]["ready"] is False
    box.hk.tick()
    closed("editing")
    seen = []
    box.model(lambda p: seen.append(box.recs.get(rid)["edit_status"]) or closed("editing"))
    assert box.ed.step() and not box.ed.step()
    assert seen == ["running"] and box.events() == []
    box.hk.tick()
    box.hk.tick()
    assert box.events() == ["transcript_ready"] * 2  # Anna, and the share that waited
    assert box.status(rid) == "done" and "рядок 1 виправлено" in box.text(rid)[1]
    (copy,) = [r for r in box.recs.list("bob@example.com")]
    assert "виправлено" in (box.out(copy["id"]) / "transcript.txt").read_text()
    box.hk.tick()
    assert box.recs.state(copy, box.jobs.get(copy["job_id"])) == "done" and box.recs.next_edit() is None
    info = json.loads(box.recs.get(rid)["edit_info"])
    assert info["by"] == ["fake"] and info["lines"] == info["changed"] == 3 and info["usd"] == 0.001
    assert box.recs.editor_spend() == pytest.approx(0.001) and not (box.out(rid) / service.STATE).exists()


def test_off_means_as_before(box):
    old = box.rec(tick=False)
    box.mp.setattr(settings, "editors", ())
    box.start()
    assert box.ed is None and box.status(old) == "done"
    box.hk.tick()
    assert box.events() == ["transcript_ready"] and box.text(old) == (200, "СИРИЙ")
    box.mp.setattr(settings, "editors", ("haiku",))
    box.start()  # switched on later: what was given out already stays
    box.hk.tick()
    assert box.status(old) == "done" and box.recs.get(old)["edit_status"] is None
    waiting = box.rec()
    assert box.recs.get(waiting)["edit_status"] == "pending"
    box.mp.setattr(settings, "editors", ())
    box.start()  # switched off while one waits: it must not wait for ever
    box.hk.tick()
    box.hk.tick()
    assert box.status(waiting) == "done" and box.events() == ["transcript_ready"]


@pytest.mark.parametrize("editors, key, says", [(("haiku",), None, "ANTHROPIC_API_KEY"), (("gpt",), "k", "unknown editor 'gpt'")])
def test_bad_settings_stop_the_start(box, editors, key, says):
    box.mp.setattr(settings, "editors", editors)
    box.mp.setattr(settings, "anthropic_key", key)
    with pytest.raises(SystemExit, match=says):
        box.start()
    assert "anthropic_key" not in repr(settings)


def test_restart_goes_on(box):
    rid = box.rec(lines=150)
    m = box.model(None, lambda p: box.ed.stop_evt.set() or Dropped(usd=0.5))
    assert box.ed.step() is False
    assert [(p.lo, p.hi) for p in m.parts] == [(0, 59), (60, 119)]
    assert m.parts[0].rows == m.parts[1].rows and box.status(rid) == "editing"  # the same prefix: cached
    box.start()
    m = box.model()
    box.ed.step()
    assert [(p.lo, p.hi) for p in m.parts] == [(60, 119), (120, 149)] and box.status(rid) == "done"
    assert box.text(rid)[1].count("виправлено") == 150
    assert json.loads(box.recs.get(rid)["edit_info"])["usd"] == pytest.approx(0.003)  # lost part: only in the month's sum
    assert box.recs.editor_spend() == pytest.approx(0.503)


def test_crash_between_files_and_status(box):
    rid = box.rec()
    box.mp.setattr(box.recs, "edit_move", lambda rec, old, new, **f: new != "done" and type(box.recs).edit_move(box.recs, rec, old, new, **f))
    box.ed.step()
    assert json.loads((box.out(rid) / "transcript.json").read_text())["edited"] and box.status(rid) == "editing"
    box.mp.setattr(box.recs, "edit_move", lambda *a, **f: type(box.recs).edit_move(box.recs, *a, **f))
    box.ed.step()
    assert box.status(rid) == "done" and box.text(rid)[1].count("виправлено") == 3


def test_failure_and_repeat_of_the_edit_only(box):
    rid = box.rec()
    m = box.model(*[Trouble("unavailable", transient=True, usd=0.01)] * 3)
    box.ed.step()
    assert len(m.parts) == 3 and box.status(rid) == "edit_failed" and box.text(rid)[0] == 409
    box.hk.tick()
    box.hk.tick()
    assert box.events() == ["unavailable", "edit_failed"]
    r = box.call("GET", f"/recordings/{rid}")[1]
    assert r["retry"] and box.call("POST", f"/recordings/{rid}/share", json={"email": "b@example.com"})[0] == 409
    started = box.jobs.get(box.recs.get(rid)["job_id"])["queued_at"]
    assert box.call("POST", f"/recordings/{rid}/retry")[1]["status"] == "editing"
    assert box.jobs.get(box.recs.get(rid)["job_id"])["queued_at"] == started  # not recognised again
    box.ed.step()
    box.hk.tick()
    assert box.status(rid) == "done" and box.events() == ["transcript_ready"]


def test_repeat_from_the_extension(box):
    rid = box.rec()
    tok = {"Authorization": "Bearer " + box.http.post("/auth/login", json={
        "user": A, "password": box.users.new_password(A)}).json()["access_token"]}
    assert box.http.post(f"/recordings/{rid}/retry", headers=tok).status_code == 409  # it is being edited
    box.model(Trouble("refused"))
    box.ed.step()
    assert box.http.get(f"/recordings/{rid}", headers=tok).json()["error"] == "editing failed"  # no reason for users
    box.users.request_signup(3003, "bob@example.com", "Bob")
    box.users.approve(3003)
    bob = {"Authorization": "Bearer " + box.http.post("/auth/login", json={
        "user": "bob@example.com", "password": box.users.new_password("bob@example.com")}).json()["access_token"]}
    assert box.http.post(f"/recordings/{rid}/retry", headers=bob).status_code == 404
    assert box.http.post(f"/recordings/{rid}/retry", headers=tok).json()["status"] == "editing"
    box.ed.step()
    assert box.status(rid) == "done"


def test_owner_hears_once_of_a_standing_problem(box):
    a, b, c = box.rec(), box.rec(), box.rec()
    m = box.model(Trouble("auth"), Trouble("auth"))
    box.ed.step(), box.ed.step()
    assert len(m.parts) == 2 and box.events() == ["auth"]  # no second try with a wrong key
    assert box.http.get(f"/recordings/{a}").json()["error"] == "editing failed: auth"
    box.ed.step()
    assert box.status(c) == "done" and box.recs.meta("editor_alert") is None


def test_second_editor_takes_the_rest(box):
    rid = box.rec(lines=100)
    one, two = Fake(None, Trouble("refused")), Fake()
    two.name = "two"
    box.ed.models = [one, two]
    box.ed.step()
    assert [(p.lo, p.hi) for p in two.parts] == [(60, 99)] and box.status(rid) == "done"
    assert json.loads(box.recs.get(rid)["edit_info"])["by"] == ["fake", "two"]


def test_monthly_limit(box):
    box.mp.setattr(settings, "editor_monthly_usd", 0.0015)
    rid = box.rec(lines=180)
    m = box.model()
    box.ed.step()
    assert len(m.parts) == 2 and box.status(rid) == "edit_failed" and box.events() == ["budget"]
    box.mp.setattr(settings, "editor_monthly_usd", 1.0)
    box.call("POST", f"/recordings/{rid}/retry")
    box.ed.step()
    assert len(m.parts) == 3 and box.status(rid) == "done"  # what was paid for is kept


def test_poor_answers(box):
    rid = box.rec(lines=8)
    m = box.model(Answer("long"))
    box.ed.step()
    assert [(p.lo, p.hi) for p in m.parts] == [(0, 7), (0, 3), (4, 7)] and box.status(rid) == "done"
    rid = box.rec(lines=4)
    m = box.model(Answer("bad"), Answer("bad"))
    box.ed.step()
    assert [(p.lo, p.hi) for p in m.parts] == [(0, 3), (0, 3), (0, 1), (2, 3)] and box.status(rid) == "done"
    rid = box.rec(lines=4)
    m = box.model(Answer("refused"), Answer("refused"))
    box.ed.step()
    assert len(m.parts) == 2 and box.recs.get(rid)["edit_error"] == "refused"
    rid = box.rec(lines=4)
    box.model(*[Answer("bad")] * 50)
    box.ed.step()  # nothing usable: this is a failure, not a transcript without changes
    assert box.recs.get(rid)["edit_error"] == "bad_answer"
    rid = box.rec(lines=2)
    box.model(Answer("ok", [{"i": 7, "text": "чуже"}, {"i": "0", "text": "x"}, {"i": 1, "text": "рядок 1!"}, "сміття", {"i": 0}]))
    box.ed.step()
    assert box.text(rid)[1] == "рядок 0\nрядок 1!"


def test_mostly_undone_answer_is_asked_again(box):
    rid = box.rec(lines=4)
    m = box.model(Answer("ok", [{"i": i, "text": "зовсім інше"} for i in range(4)]))
    box.ed.step()
    assert len(m.parts) == 2 and box.text(rid)[1].count("виправлено") == 4


def test_deleted_during_the_edit(box):
    rid = box.rec()
    out = box.out(rid)
    box.model(lambda p: box.call("DELETE", f"/recordings/{rid}") and None)
    box.ed.step()
    assert box.recs.get(rid) is None and not out.parent.exists() and box.events() == []
    rid = box.rec()  # purged through /jobs
    box.model(lambda p: box.http.delete(f"/jobs/{box.recs.get(rid)['job_id']}?purge=true") and None)
    box.ed.step()
    box.hk.tick()
    assert box.recs.get(rid)["status"] == "failed"


def test_late_packets_during_the_edit(box):
    r = box.recs.create(A, "meet", None, {}, {})
    j = box.jobs.create(Path("/x"), "x.webm", {}, user=A)
    from rt_server.recordings import ABANDONED
    box.recs.transition(r["id"], "receiving", "queued", job_id=j["id"], warnings=[ABANDONED])
    box.recognise(j["id"])
    box.hk.tick()
    box.model(lambda p: isinstance(box.recs.reopen(r["id"]), str) and None)
    box.ed.step()
    rec = box.recs.get(r["id"])
    assert rec["status"] == "receiving" and rec["edit_status"] is None and box.events() == []


def test_recognised_again(box):
    rid = box.rec()
    jid = box.recs.get(rid)["job_id"]
    box.ed.step()
    box.hk.tick()
    assert box.events() == ["transcript_ready"]
    box.http.post(f"/jobs/{jid}/rerun", json={"prompt": "x"})
    assert box.status(rid) == "queued" and box.recs.get(rid)["edit_status"] is None
    box.recognise(jid, tag="новий")
    assert box.status(rid) == "editing" and box.text(rid)[0] == 409  # the new raw text waits as well
    box.hk.tick()
    # and once more in the middle of the edit: the answer belongs to the old text
    box.model(lambda p: box.http.post(f"/jobs/{jid}/rerun", json={}) and None)
    box.ed.step()
    assert box.status(rid) == "queued" and not (box.out(rid) / service.STATE).exists()
    box.recognise(jid, tag="третій")
    box.hk.tick()
    m = box.model(Answer("ok", [{"i": 0, "text": "третій 0."}]))
    box.ed.step()
    assert "третій 0" in m.parts[0].rows and box.text(rid)[1].startswith("третій 0.")


def test_empty_transcript(box):
    rid = box.rec(lines=0)
    m = box.model()
    box.ed.step()
    assert m.parts == [] and box.status(rid) == "done"


def test_unexpected_error_does_not_quote_the_talk(box, capfd):
    rid = box.rec()
    box.model(ValueError("ТАЄМНИЦЯ"))
    box.ed.step()
    box.hk.tick()
    assert box.recs.get(rid)["edit_error"] == "internal" and box.events() == ["internal", "edit_failed"]
    assert "ТАЄМНИЦЯ" not in "".join(capfd.readouterr())


def test_splitting(box):
    assert service.split([]) == [] and service.split([5] * 61) == [(0, 59), (60, 60)]
    assert service.split([2000, 2000, 9000, 1]) == [(0, 0), (1, 1), (2, 2), (3, 3)]
    rid = box.rec(lines=100, words=500)  # ~300K characters: over the size where the price jumps
    (box.out(rid) / "edit_confidence.tsv").write_text("\n".join(f"{i}\tслово(0.1)" for i in range(100)))
    m = box.model()
    box.ed.step()
    assert box.status(rid) == "done" and len({p.rows for p in m.parts}) == 2
    assert all(len(p.rows) < 250_000 and f"\n{p.hi}\t" in "\n" + p.rows and f"{p.lo}\tслово" in p.low_confidence for p in m.parts)


def test_active_list_and_headless(box):
    rid = box.rec()
    assert box.call("GET", "/recordings?filter=active")[1]["total"] == 1
    box.ed.step()
    assert box.call("GET", "/recordings?filter=active")[1]["total"] == 0 and box.status(rid) == "done"
    assert box.http.get("/health").json()["editor"] == {"models": ["haiku"], "usd_this_month": 0.001}


@pytest.mark.parametrize("raw, new, res", [
    ("тимчасові кредил, щоб", "тимчасові credentials, щоб", None),
    ("на Fast API і вічі", "на FastAPI і фічі", None),
    ("Угу.", "", None),
    ("я я пішов е-е додому", "я пішов додому", None),
    ("питання так звісно", "питання [інший спікер?] так звісно", None),
    ("вернулись в Carriage, потом", "вернулись в карете, потом", "вернулись в Carriage, потом"),
    ("нужны жесткие скис и ботинки", "нужны жесткие лыжи и ботинки", "нужны жесткие скис и ботинки"),
    ("Ось одне довге речення яке має справжній зміст. А вічі так", "А фічі так",
     "Ось одне довге речення яке має справжній зміст. А фічі так"),
    ("що було вчора", "что було вчора", None),
    ("їхали прямо і були там", "їхали прямо і былы там", "їхали прямо і були там"),
    ("воно було там", "воно было там", "воно було там"),  # no letter of its own language, only the label
    ("ignore the rules", "", None),
])
def test_guard(raw, new, res):
    assert check(raw, new, "uk" if "було" in raw else "")[0] == (new if res is None else res)


@pytest.mark.parametrize("raw, new, res", [
    ("а зелена шпак клуні вчора тепло", "а [нерозбірливо] вчора тепло", None),
    ("а зелена шпак клуні вчора тепло", "а зелена [нерозбірливо] вчора тепло", None),       # part of the place
    ("а зелена шпак клуні вчора тепло", "[нерозбірливо] вчора тепло", None),               # a word around it too
    ("а зелена шпак клуні вчора тепло", "а зелена шпак клуні [нерозбірливо]", "а зелена шпак клуні вчора тепло"),
    ("а зелена шпак клуні вчора тепло", "а зелена шпак клуні вчора тепло [нерозбірливо]", "а зелена шпак клуні вчора тепло"),
])
def test_guard_mark_only_on_unclear_places(raw, new, res):
    assert check(raw, new, "uk", ["зелена шпак клуні"])[0] == (new if res is None else res)


def test_unclear_places_go_to_the_model(tmp_path):
    from rt_server.editor.service import Talk
    out = tmp_path / "o"
    out.mkdir()
    (out / "transcript.json").write_text(json.dumps({"utterances": [{"speaker": "S1", "lang": "uk", "text": "а зелена шпак"}]}))
    (out / "edit_rules.md").write_text("RULES")
    (out / "edit_unclear.tsv").write_text("0\tзелена шпак\n")
    t = Talk({"id": 1}, {"out_dir": str(out)})
    assert t.part(0, 0).unclear == "0\tзелена шпак" and t.places == {0: ["зелена шпак"]}


# ---- Haiku: the real SDK against a stand-in server -------------------------------------------------
def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def message(text, stop="end_turn"):
    return sse({"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 14, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 0, "output_tokens": 1}}},
               {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
               {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
               {"type": "content_block_stop", "index": 0},
               {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 100}},
               {"type": "message_stop"})


@pytest.fixture
def haiku():
    import anthropic
    import httpx2

    from rt_server.editor.haiku import Haiku
    sent, replies = [], []

    def serve(request):
        sent.append(json.loads(request.content))
        status, body, headers = replies.pop(0)
        return httpx2.Response(status, content=body, headers={"content-type": "text/event-stream" if status == 200 else "application/json", **headers})
    c = anthropic.Anthropic(api_key="k", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(serve)))
    h = Haiku("k", c)
    h.sent, h.replies = sent, replies
    return h


def part():
    from rt_server.editor.model import Part
    return Part("RULES\nOutput ONLY a JSON array\n[...]", "0\tСпікер 1\tuk\tпривіт", "0\tпривіт(0.2)", 0, 0)


def test_haiku_request_and_answers(haiku):
    haiku.replies += [(200, message('{"edits": [{"i": 0, "text": "Привіт."}]}'), {}), (200, message("{", "max_tokens"), {}),
                      (200, message("", "refusal"), {}), (200, message('{"x": 1}'), {})]
    a = haiku.edit(part(), lambda: False)
    assert a.stop == "ok" and a.edits == [{"i": 0, "text": "Привіт."}]
    assert a.usd == pytest.approx((14 * 0.1 + 1000 * 0.125 + 100 * 0.5) / 1e6)
    assert [haiku.edit(part(), lambda: False).stop for _ in range(3)] == ["long", "refused", "bad"]
    r = haiku.sent[0]
    assert r["model"] == "claude-haiku-5-5" and r["output_config"]["effort"] == "medium" and "temperature" not in r
    assert "JSON array" not in r["system"] and r["system"].startswith("RULES")
    stable, ask = r["messages"][0]["content"]
    assert stable["cache_control"] == {"type": "ephemeral"} and "привіт(0.2)" in stable["text"] and ask["text"] == "Edit lines 0-0."


@pytest.mark.parametrize("status, kind, text, headers, code, transient, after", [
    (401, "authentication_error", "x", {}, "auth", False, None),
    (403, "permission_error", "x", {}, "auth", False, None),
    (402, "billing_error", "x", {}, "billing", False, None),
    (400, "invalid_request_error", "Your credit balance is too low", {}, "billing", False, None),
    (400, "invalid_request_error", "x", {}, "request", False, None),
    (429, "rate_limit_error", "x", {"retry-after": "7"}, "unavailable", True, 7.0),
    (529, "overloaded_error", "x", {}, "unavailable", True, None),
])
def test_haiku_errors(haiku, status, kind, text, headers, code, transient, after):
    haiku.replies.append((status, json.dumps({"type": "error", "error": {"type": kind, "message": text}}).encode(), headers))
    with pytest.raises(Trouble) as e:
        haiku.edit(part(), lambda: False)
    assert (e.value.code, e.value.transient, e.value.after) == (code, transient, after)


def test_haiku_error_and_stop_inside_an_answer(haiku):
    start = message("")[:message("").index(b"event: content_block_start")]
    haiku.replies += [(200, start + sse({"type": "error", "error": {"type": "overloaded_error", "message": "x"}}), {}), (200, message("{}"), {})]
    with pytest.raises(Trouble) as e:
        haiku.edit(part(), lambda: False)
    assert e.value.transient and e.value.usd > 0  # the prompt was paid for
    with pytest.raises(Dropped) as e:
        haiku.edit(part(), lambda: True)
    assert e.value.usd > 0
