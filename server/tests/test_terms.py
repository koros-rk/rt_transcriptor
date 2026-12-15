"""Domain terms: users' lists (public API and bot), the copy in the job folder, --terms on the
pipeline's command line, reruns and retries with the same terms, privacy between users."""
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from rt_server import api
from rt_server import terms as T
from rt_server.config import settings

PW = "correct horse battery"
KEY = "b" * 40
OWNER, ANNA = 1001, 2002
WORDS = "# products\nAsterisk\nRabbitMQ = ребітемкю, ребіт\nTkPhone\n"
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg needed")

# the pipeline: writes its command line and the terms it was given
STUB = r'''
import json, pathlib, sys
a = sys.argv[1:]
out = pathlib.Path(a[a.index("-o") + 1]); out.mkdir(parents=True, exist_ok=True)
t = pathlib.Path(a[a.index("--terms") + 1]).read_text(encoding="utf-8") if "--terms" in a else None
(out / "run.json").write_text(json.dumps({"argv": a, "terms": t}), encoding="utf-8")
'''


@pytest.fixture
def box(tmp_path, monkeypatch):
    from rt_server.housekeeping import Housekeeper
    from rt_server.jobs import JobStore, Worker
    from rt_server.recordings import RecordingStore
    from rt_server.users import UserStore
    exe = tmp_path / "bin" / "rt-transcribe"
    exe.parent.mkdir()
    (tmp_path / "stub.py").write_text(STUB)
    exe.write_text(f"#!{sys.executable}\nimport runpy; runpy.run_path({str(tmp_path / 'stub.py')!r}, run_name='__main__')\n")
    exe.chmod(0o755)
    for k, v in {"data_dir": tmp_path / "data", "bot_key": KEY, "bot_admins": (OWNER,), "quota_hours": 0.0,
                 "transcribe_cmd": str(exe), "allowed_dirs": [tmp_path]}.items():
        monkeypatch.setattr(settings, k, v)
    jobs = JobStore(settings.db_path)
    recs = RecordingStore(settings.db_path, settings.recordings_dir)
    users = UserStore(settings.users_db_path)
    worker = Worker(jobs)
    hk = Housekeeper(jobs, worker, recs, users)
    for k, v in {"store": jobs, "recs": recs, "users": users, "worker": worker, "housekeeper": hk}.items():
        monkeypatch.setattr(api, k, v)
    b = Box()
    b.jobs, b.recs, b.users, b.hk, b.worker, b.tmp = jobs, recs, users, hk, worker, tmp_path
    b.http = TestClient(api.create_app(mount_mcp=False), base_url="http://127.0.0.1", client=("127.0.0.1", 1))
    return b


class Box:
    def user(self, name):
        self.users.add(name, PW)
        r = self.http.post("/auth/login", json={"user": name, "password": PW})
        return {"Authorization": f"Bearer {r.json()['access_token']}", "Origin": "chrome-extension://abc"}

    def run(self, jid):
        """One run of the job by the real worker code, with the stub pipeline."""
        job = self.jobs.claim_next()
        assert job["id"] == jid
        self.worker._run_job(job)
        job = self.jobs.get(jid)
        assert job["status"] == "done", job
        return json.loads((Path(job["out_dir"]) / "run.json").read_text(encoding="utf-8"))

    def bot(self, tg, method, path, **kw):
        return self.http.request(method, "/bot" + path, headers={"X-RT-Bot-Key": KEY, "X-RT-Telegram": str(tg),
                                                                  **kw.pop("headers", {})}, **kw)


@pytest.fixture(scope="module")
def webm(tmp_path_factory):
    p = tmp_path_factory.mktemp("a") / "tone.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:a", "libopus", "-b:a", "48k", "-f", "webm", str(p)], check=True)
    return p.read_bytes()


def test_clean_and_count():
    assert T.clean(WORDS.encode()) == WORDS and T.count(WORDS) == 3
    assert T.clean("﻿a\r\nb\r\n\r\n") == "a\nb\n"
    assert T.clean("\n# only a comment\n\n") == "# only a comment\n" and T.clean(" \n ") == "" and T.count("# x\n\n") == 0
    assert T.count("C# = сі шарп\n") == 1  # "C#" is a term, not a comment
    for bad in (b"\xff\xfe", "x" * (T.MAX_BYTES + 1), "a\x00b", "y" * (T.MAX_LINE + 1), "\n" * T.MAX_LINES):
        with pytest.raises(T.TermsError) as e:
            T.clean(bad)
        assert "x" * 20 not in str(e.value)  # the error never quotes the list
    assert T.check_name(" Проєкт  TkPhone ") == "Проєкт TkPhone"
    for bad in ("", "../x", "a/b", "x" * 41, ".hidden"):
        with pytest.raises(T.TermsError):
            T.check_name(bad)


def test_admin_job_terms_and_rerun(box):
    audio = box.tmp / "call.wav"
    audio.write_bytes(b"RIFF")
    r = box.http.post("/jobs/from-path", json={"path": str(audio), "options": {"terms": WORDS}})
    assert r.status_code == 201, r.text
    job = r.json()
    assert job["terms"] == 3 and "terms" not in job["options"]  # the count only, never the text
    assert "RabbitMQ" not in json.dumps(box.http.get("/jobs").json())
    f = T.job_file(Path(api.store.get(job["id"])["out_dir"]).parent)
    assert f.stat().st_mode & 0o777 == 0o600
    run = box.run(job["id"])
    assert run["terms"] == WORDS and run["argv"][run["argv"].index("--terms") + 1] == str(f)
    # the job folder's copy is not one of the files a client can fetch
    names = [x["name"] for x in box.http.get(f"/jobs/{job['id']}/files").json()]
    assert "terms.txt" not in names and box.http.get(f"/jobs/{job['id']}/files/..%2Fterms.txt").status_code == 404
    # rerun with a hint only: the same terms
    assert box.http.post(f"/jobs/{job['id']}/rerun", json={"prompt": "TkPhone"}).status_code == 200
    assert box.run(job["id"])["terms"] == WORDS
    # new terms from a file, then none
    tf = box.tmp / "work.txt"
    tf.write_text("Kubernetes\n", encoding="utf-8")
    assert box.http.post(f"/jobs/{job['id']}/rerun", json={"terms_path": str(tf)}).json()["terms"] == 1
    assert box.run(job["id"])["terms"] == "Kubernetes\n"
    assert "terms" not in box.http.post(f"/jobs/{job['id']}/rerun", json={"terms": ""}).json()
    assert "--terms" not in box.run(job["id"])["argv"]
    # limits and the path rules
    assert box.http.post("/jobs/from-path", json={"path": str(audio), "options": {"terms": "a\x00"}}).status_code == 422
    assert box.http.post("/jobs/from-path", json={"path": str(audio), "terms_path": "/etc/hosts"}).status_code == 403
    # multipart upload with a terms file
    r = box.http.post("/jobs", files={"file": ("a.wav", b"RIFF"), "terms": ("t.txt", WORDS.encode())})
    assert r.status_code == 201 and r.json()["terms"] == 3


def test_edit_request_has_terms(box):
    audio = box.tmp / "c.wav"
    audio.write_bytes(b"RIFF")
    jid = box.http.post("/jobs/from-path", json={"path": str(audio)}).json()["id"]
    out = Path(api.store.get(jid)["out_dir"])
    for name, text in {"edit_request.json": "{}", "edit_rules.md": "rules", "edit_input.tsv": "0\tA\tuk\tx",
                       "edit_terms.txt": "RabbitMQ = ребіт\n", "edit_unclear.tsv": "0\tx\n"}.items():
        (out / name).write_text(text, encoding="utf-8")
    api.store.update(jid, status="done")
    r = box.http.get(f"/jobs/{jid}/edit-request").json()
    assert r["terms"] == "RabbitMQ = ребіт\n" and r["unclear"] == "0\tx\n"


def test_lists_are_private_and_reach_the_recording(box, webm):
    anna, bob = box.user("anna"), box.user("bob")
    assert box.http.put("/me/terms/Робота", content=WORDS.encode(), headers=anna).json()["terms"] == 3
    assert box.http.put("/me/terms/other", content=b"Kafka\n", headers=anna).status_code == 200
    assert box.http.get("/me/terms/" + quote("Робота"), headers=anna).text == WORDS
    # another user sees nothing of it and cannot pick it
    assert box.http.get("/me/terms", headers=bob).json() == []
    assert box.http.get("/me/terms/" + quote("Робота"), headers=bob).status_code == 404
    assert box.http.post("/recordings", json={"platform": "meet", "options": {"terms": "Робота"}},
                         headers=bob).status_code == 422
    # limits
    assert box.http.put("/me/terms/big", content=b"x\n" * (T.MAX_BYTES // 2 + 1), headers=anna).status_code == 413
    assert box.http.put("/me/terms/bad", content=b"\xff\xfe", headers=anna).status_code == 422
    assert box.http.put("/me/terms/" + quote("a/b", safe=""), content=b"x", headers=anna).status_code in (404, 422)
    # default list, then a recording that uses it; a later change of the default does not reach it
    assert box.http.patch("/me", json={"terms": "Робота"}, headers=anna).json()["settings"]["terms"] == "Робота"
    assert box.http.patch("/me", json={"terms": "nope"}, headers=anna).status_code == 422
    lists = {x["name"]: x for x in box.http.get("/me/terms", headers=anna).json()}
    assert lists["Робота"]["default"] and not lists["other"]["default"]

    def record(**opts):
        r = box.http.post("/recordings", json={"platform": "meet", "options": opts}, headers=anna)
        assert r.status_code == 201, r.text
        rid = r.json()["id"]
        assert box.http.put(f"/recordings/{rid}/chunks/0", content=webm, headers=anna).status_code == 204
        return rid

    by_default, picked, none = record(), record(terms="other"), record(terms="")
    box.http.patch("/me", json={"terms": "other"}, headers=anna)
    for rid in (by_default, picked, none):
        assert box.http.post(f"/recordings/{rid}/finish", json={"chunks": 1}, headers=anna).status_code == 202
    assert box.http.get(f"/recordings/{by_default}", headers=anna).json()["terms"] == "Робота"
    box.hk.tick()
    got = {}
    for rid in (by_default, picked, none):
        jid = box.recs.get(rid)["job_id"]
        got[rid] = box.run(jid)["terms"]
    assert got == {by_default: WORDS, picked: "Kafka\n", none: None}
    # deleting a list drops it as the default; jobs keep their copy
    assert box.http.delete("/me/terms/other", headers=anna).status_code == 200
    assert box.http.get("/me", headers=anna).json()["settings"]["terms"] is None
    assert T.job_file(Path(box.jobs.get(box.recs.get(picked)["job_id"])["out_dir"]).parent).exists()


def test_bot_lists_and_uploads(box, tmp_path):
    mp3 = tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", str(mp3)], check=True)
    for tg, email in ((OWNER, "owner@example.com"), (ANNA, "anna@example.com")):
        assert box.bot(tg, "POST", "/signup", json={"email": email, "name": "N"}).is_success
    box.bot(OWNER, "POST", f"/admin/signups/{ANNA}", json={"approve": True})
    assert box.bot(ANNA, "PUT", "/terms/main", content=WORDS.encode()).json()["terms"] == 3
    assert box.bot(OWNER, "GET", "/terms").json() == []  # not even the owner of the server
    assert box.bot(ANNA, "PATCH", "/me", json={"terms": "main"}).json()["terms"] == "main"
    assert box.bot(ANNA, "PATCH", "/me", json={"notify_expiry": False}).json()["terms"] == "main"

    def upload(**h):
        r = box.bot(ANNA, "POST", "/files", content=mp3.read_bytes(), headers={"X-File-Name": "a.mp3", **h})
        assert r.status_code == 201, r.text
        job = box.recs.get(r.json()["id"])["job_id"]
        return job, box.run(job)["terms"]

    assert upload()[1] == WORDS
    assert upload(**{"X-RT-Terms": ""})[1] is None
    assert box.bot(ANNA, "POST", "/files", content=mp3.read_bytes(), headers={"X-RT-Terms": "nope"}).status_code == 422
    # a retry of a failed job runs with the same terms
    jid, _ = upload()
    box.jobs.update(jid, status="failed", finished=time.time())
    rid = next(r["id"] for r in box.recs.list("anna@example.com") if r["job_id"] == jid)
    assert box.bot(ANNA, "POST", f"/recordings/{rid}/retry").is_success
    assert box.run(jid)["terms"] == WORDS


def test_editor_gets_the_terms(tmp_path):
    from rt_server.editor.haiku import Haiku
    from rt_server.editor.model import Part
    req = Haiku("k", client=object()).request(Part("rules", "0\tA\tuk\tx", "", 0, 0, terms="RabbitMQ = ребіт"))
    stable = req["messages"][0]["content"][0]["text"]
    assert stable.startswith('<terms file="edit_terms.txt">\nRabbitMQ = ребіт\n</terms>')
    no = Haiku("k", client=object()).request(Part("rules", "0\tA\tuk\tx", "", 0, 0))
    assert "<terms" not in no["messages"][0]["content"][0]["text"]


def test_server_default_terms(box, webm, tmp_path, monkeypatch):
    from rt_server import config
    # the variables: text (also with literal \n from a dashboard) or a file; bad ones stop the start
    monkeypatch.setenv("RT_DEFAULT_TERMS", "Asterisk\\nTkPhone")
    assert config._default_terms() == "Asterisk\nTkPhone\n"
    monkeypatch.delenv("RT_DEFAULT_TERMS")
    f = tmp_path / "server-terms.txt"
    f.write_text(WORDS, encoding="utf-8")
    monkeypatch.setenv("RT_DEFAULT_TERMS_FILE", str(f))
    assert config._default_terms() == WORDS
    f.write_bytes(b"secret\x00word")
    with pytest.raises(SystemExit) as e:
        config._default_terms()
    assert "secret" not in str(e.value) and "RT_DEFAULT_TERMS_FILE" in str(e.value)
    monkeypatch.delenv("RT_DEFAULT_TERMS_FILE")
    assert config._default_terms() is None

    monkeypatch.setattr(settings, "default_terms", WORDS)
    # /jobs: the server's terms unless the job names its own or switches them off
    audio = box.tmp / "d.wav"
    audio.write_bytes(b"RIFF")
    plain = box.http.post("/jobs/from-path", json={"path": str(audio)}).json()
    off = box.http.post("/jobs/from-path", json={"path": str(audio), "options": {"terms": ""}}).json()
    own = box.http.post("/jobs/from-path", json={"path": str(audio), "options": {"terms": "Kafka"}}).json()
    assert (plain["terms"], "terms" in off, own["terms"]) == (3, False, 1)
    assert [box.run(j["id"])["terms"] for j in (plain, off, own)] == [WORDS, None, "Kafka\n"]
    # recordings: the user's default list first, then the server's
    anna, bob = box.user("anna"), box.user("bob")
    box.http.put("/me/terms/mine", content=b"Kafka\n", headers=bob)
    box.http.patch("/me", json={"terms": "mine"}, headers=bob)

    def record(who, **opts):
        r = box.http.post("/recordings", json={"platform": "meet", "options": opts}, headers=who)
        rid = r.json()["id"]
        box.http.put(f"/recordings/{rid}/chunks/0", content=webm, headers=who)
        box.http.post(f"/recordings/{rid}/finish", json={"chunks": 1}, headers=who)
        return rid

    rids = [record(anna), record(anna, terms=""), record(bob)]
    assert [box.http.get(f"/recordings/{r}", headers=anna if i < 2 else bob).json()["terms"]
            for i, r in enumerate(rids)] == [None, "", "mine"]
    box.hk.tick()
    assert [box.run(box.recs.get(r)["job_id"])["terms"] for r in rids] == [WORDS, None, "Kafka\n"]
