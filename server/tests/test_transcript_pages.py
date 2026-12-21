"""GET /jobs/{id}/transcript?page=true: a transcript in parts of whole utterances (service.Jobs
.transcript_page), with a stand-in pipeline and apply-edits (no GPU)."""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rt_server import api, service
from rt_server.config import settings

# the pipeline: what a headless run leaves in out/, plus its command line
PIPELINE = r'''#!{py}
import json, pathlib, sys
a = sys.argv[1:]
out = pathlib.Path(a[a.index("-o") + 1]); out.mkdir(parents=True, exist_ok=True)
u = [{{"speaker": "Спікер 1", "start": 0.0, "end": 1.0, "lang": "uk", "text": "добрий день"}},
     {{"speaker": "Спікер 2", "start": 1.0, "end": 2.0, "lang": "uk", "text": "ну ну привіт"}}]
w = lambda n, s: (out / n).write_text(s, encoding="utf-8")
w("transcript.json", json.dumps({{"source": a[0], "utterances": u}}, ensure_ascii=False))
md = lambda u: "\n".join(["# Транскрипція: call.wav", "", "_Модель: hybrid_", ""] +
                         [f"**[00:00:0{{i}}] {{x['speaker']}}** `uk`: {{x['text']}}\n" for i, x in enumerate(u)])
w("transcript.md", md(u))
w("transcript.txt", "".join(f"[00:00:0{{i}}] {{x['speaker']}}: {{x['text']}}\n" for i, x in enumerate(u)))
w("transcript.srt", "\n".join(f"{{i}}\n00:00:0{{i}},000 --> 00:00:0{{i}},900\n{{x['speaker']}}: {{x['text']}}\n"
                             for i, x in enumerate(u, 1)))
w("edit_request.json", json.dumps({{"state": "raw ASR"}}))
w("edit_rules.md", "follow the rules")
w("edit_input.tsv", "".join(f"{{i}}\t{{x['speaker']}}\t{{x['lang']}}\t{{x['text']}}\n" for i, x in enumerate(u)))
if "--terms" in a:
    w("edit_terms.txt", pathlib.Path(a[a.index("--terms") + 1]).read_text(encoding="utf-8"))
w("result.json", json.dumps({{"mode": "headless", "files": ["transcript.md"]}}))
w("run.json", json.dumps({{"argv": a}}))
'''

APPLY = r'''#!{py}
import json, sys
from pathlib import Path
d = Path(sys.argv[1]); cur = json.loads((d / "transcript.json").read_text())
if not cur.get("edited"):
    (d / "transcript_raw.json").write_text(json.dumps(cur))
raw = json.loads((d / "transcript_raw.json").read_text())
e = {{x["i"]: x["text"] for x in json.loads(Path(sys.argv[2]).read_text())}}
if any(i >= len(raw["utterances"]) for i in e):
    sys.exit("edits reference indices not in transcript_raw.json")
texts = {{x.get("orig_i", i): x["text"] for i, x in enumerate(cur["utterances"])}}  # earlier batches stay
texts.update(e)
u = [{{**x, "text": texts.get(i, ""), "orig_i": i}} for i, x in enumerate(raw["utterances"])]
u = [x for x in u if x["text"]]
(d / "transcript.json").write_text(json.dumps({{**raw, "edited": True, "utterances": u}}))
(d / "transcript.md").write_text("\n".join(["# T", ""] + [f"**[00:00:00] {{x['speaker']}}** `uk`: {{x['text']}}\n"
                                                         for x in u]))
print(f"applied {{len(e)}}")
'''


def _exe(path: Path, body: str) -> str:
    path.write_text(body.format(py=sys.executable))
    path.chmod(0o755)
    return str(path)


class _Logged:
    """service.Jobs that notes each operation, like the HTTP request log: (operation, args)."""

    def __init__(self, jobs, sent):
        self._jobs, self._sent = jobs, sent

    def __getattr__(self, name):
        fn = getattr(self._jobs, name)

        def call(*args):
            self._sent.append((name, args[1:] if args and hasattr(args[0], "role") else args))
            return fn(*args)
        return call


def _exe(path: Path, body: str) -> str:
    path.write_text(body.format(py=sys.executable))
    path.chmod(0o755)
    return str(path)



@pytest.fixture
def box(tmp_path, monkeypatch):
    from rt_server.housekeeping import Housekeeper
    from rt_server.jobs import JobStore, Worker
    from rt_server.recordings import RecordingStore
    from rt_server.users import UserStore
    for k, v in {"data_dir": tmp_path / "data", "allowed_dirs": [tmp_path], "api_key": None,
                 "transcribe_cmd": _exe(tmp_path / "rt-transcribe", PIPELINE),
                 "apply_cmd": _exe(tmp_path / "rt-apply-edits", APPLY)}.items():
        monkeypatch.setattr(settings, k, v)
    jobs = JobStore(settings.db_path)
    recs = RecordingStore(settings.db_path, settings.recordings_dir)
    users = UserStore(settings.users_db_path)
    worker = Worker(jobs)
    for k, v in {"store": jobs, "recs": recs, "users": users, "worker": worker,
                 "housekeeper": Housekeeper(jobs, worker, recs, users)}.items():
        monkeypatch.setattr(api, k, v)
    monkeypatch.setattr(worker.wake, "set", lambda: None)
    c = TestClient(api.create_app(mount_mcp=False), base_url="http://127.0.0.1")
    audio = tmp_path / "call.wav"
    audio.write_bytes(b"RIFF")
    jid = c.post("/jobs/from-path", json={"path": str(audio)}).json()["id"]
    job = jobs.claim_next()
    worker._run_job(job)
    assert jobs.get(jid)["status"] == "done"
    return c, jid, Path(jobs.get(jid)["out_dir"])


def page(c, jid, **q):
    r = c.get(f"/jobs/{jid}/transcript", params={"page": True, "format": "md", **q})
    assert r.status_code == 200, r.text
    return r.json()


def test_pages_of_whole_utterances(box):
    c, jid, _ = box
    md = page(c, jid, format="md")
    assert md["text"] == "# Транскрипція: call.wav\n\n_Модель: hybrid_\n\n**[00:00:00] Спікер 1** `uk`: добрий день" \
        "\n\n**[00:00:01] Спікер 2** `uk`: ну ну привіт"
    assert (md["total"], md["count"], md["next_offset"]) == (2, 2, None)
    first = page(c, jid, limit=1)
    assert (first["count"], first["next_offset"]) == (1, 1) and first["text"].endswith("добрий день")
    second = page(c, jid, offset=1, limit=1)
    assert second["text"] == "**[00:00:01] Спікер 2** `uk`: ну ну привіт" and second["next_offset"] is None
    assert page(c, jid, format="txt")["text"] == "[00:00:00] Спікер 1: добрий день\n[00:00:01] Спікер 2: ну ну привіт"
    assert page(c, jid, format="srt")["text"].startswith("1\n00:00:01,000")
    j = page(c, jid, format="json", offset=1)
    assert [u["text"] for u in j["utterances"]] == ["ну ну привіт"] and j["meta"]["source"].endswith("call.wav")
    assert page(c, jid, raw=True)["format"] == "json"
    assert page(c, jid, offset=9)["count"] == 0
    # without page=true: the whole file, as before
    assert c.get(f"/jobs/{jid}/transcript", params={"format": "txt"}).text.startswith("[00:00:00]")


def test_long_transcript_pages_by_size(box):
    c, jid, out = box
    line = "**[00:00:00] Спікер 1** `uk`: " + "слово " * 60
    (out / "transcript.md").write_text("# T\n\n" + "\n".join(f"{line}{i}\n" for i in range(2000)))
    seen, offset, pages = [], 0, 0
    while offset is not None:
        p = page(c, jid, offset=offset)
        assert len(p["text"]) <= service.PAGE_CHARS + 100
        seen += [int(x.rsplit(" ", 1)[1]) for x in p["text"].split("\n\n") if x.startswith("**[")]
        offset, pages = p["next_offset"], pages + 1
    assert seen == list(range(2000)) and pages > 1
