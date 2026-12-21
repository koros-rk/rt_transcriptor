"""MCP tools (docs/design/mcp.md M0, M1): a real MCP client talks in-process to the tool server. Each
test runs twice: "local", as mounted in rt-server (the tools call service.Jobs directly, no HTTP), and
"http", as rt-mcp over stdio (the tools call the HTTP API, here the app in memory). No network, no
GPU: a stand-in pipeline and apply-edits."""
import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from rt_server import api, mcp_tools
from rt_server.config import settings

KEY = "k" * 40
TOOLS = {"platform_info", "transcribe_file", "job_status", "wait_for_job", "list_jobs", "get_transcript",
         "get_edit_request", "apply_edits", "rerun", "rerun_with_hint", "cancel_job", "whoami"}
READ_ONLY = {"whoami", "platform_info", "job_status", "wait_for_job", "list_jobs", "get_transcript", "get_edit_request"}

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


@pytest.fixture(params=["local", "http"])
def box(request, tmp_path, monkeypatch):
    from rt_server.housekeeping import Housekeeper
    from rt_server.jobs import JobStore, Worker
    from rt_server.recordings import RecordingStore
    from rt_server.users import UserStore
    for k, v in {"data_dir": tmp_path / "data", "allowed_dirs": [tmp_path], "api_key": "",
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
    app = api.create_app(mount_mcp=False)
    sent = []  # every request the tools made: (method, path, auth header)

    def client():
        async def log(request):
            sent.append((request.method, request.url.path, request.headers.get("authorization")))
        headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 9)),
                                 base_url="http://127.0.0.1", headers=headers, timeout=30,
                                 event_hooks={"request": [log]})
    if request.param == "local":  # create_app bound the tools to its Jobs: they must not use HTTP
        monkeypatch.setattr(mcp_tools, "_jobs", _Logged(mcp_tools._jobs, sent))
        monkeypatch.setattr(mcp_tools, "_client", lambda: pytest.fail("HTTP call from the mounted tools"))
    else:
        monkeypatch.setattr(mcp_tools, "_jobs", None)
        monkeypatch.setattr(mcp_tools, "_client", client)
    b = Box()
    b.mode = request.param
    b.jobs, b.worker, b.tmp, b.sent, b.app = jobs, worker, tmp_path, sent, app
    b.audio = tmp_path / "call.wav"
    b.audio.write_bytes(b"RIFF")
    return b


class Box:
    def call(self, tool, **args):
        """(ok, value): the tool's structured result, or the text of its error."""
        async def go():
            async with Client(mcp_tools.mcp) as c:
                return await c.call_tool(tool, args)
        r = asyncio.run(go())
        text = "".join(getattr(x, "text", "") for x in r.content)
        if r.is_error:  # the SDK puts "Error executing tool <name>: " in front of the tool's message
            return False, text.removeprefix(f"Error executing tool {tool}: ")
        if r.structured_content is not None:
            v = r.structured_content
            return True, v.get("result", v) if set(v) == {"result"} else v
        return True, text

    def ok(self, tool, **args):
        ok, v = self.call(tool, **args)
        assert ok, v
        return v

    def run(self, jid):
        job = self.jobs.claim_next()
        assert job["id"] == jid
        self.worker._run_job(job)
        assert self.jobs.get(jid)["status"] == "done", self.jobs.get(jid)
        return json.loads((Path(self.jobs.get(jid)["out_dir"]) / "run.json").read_text())

    def done_job(self, **args):
        jid = self.ok("transcribe_file", path=str(self.audio), **args)["id"]
        self.run(jid)
        return jid


def _list_tools():
    async def go():
        async with Client(mcp_tools.mcp) as c:
            return (await c.list_tools()).tools, c.instructions
    return asyncio.run(go())


def test_tool_set_and_instructions():
    tools, instructions = _list_tools()
    assert {t.name for t in tools} == TOOLS
    assert all(t.description for t in tools)
    assert "transcribe_file" in instructions and "apply_edits" in instructions
    schema = {t.name: t.input_schema for t in tools}
    assert schema["transcribe_file"]["required"] == ["path"]
    assert set(schema["apply_edits"]["required"]) == {"job_id", "edits"}


def test_platform_info(box):
    v = box.ok("platform_info")
    assert v["status"] == "ok" and v["pipeline"] and "queued" in v
    if box.mode == "http":
        assert box.sent == [("GET", "/health", None)]


def test_transcribe_options_reach_the_pipeline(box):
    job = box.ok("transcribe_file", path=str(box.audio), speakers=2, lang="ru", prompt="TkPhone",
                 no_diarize=True, terms="Asterisk\n")
    assert job["status"] == "queued" and job["terms"] == 1
    assert box.sent[-1][:2] == (("POST", "/jobs/from-path") if box.mode == "http" else
                                ("create_from_path", box.sent[-1][1]))
    argv = box.run(job["id"])["argv"]
    assert {"--speakers=2", "--lang=ru", "--prompt=TkPhone"} <= set(argv)
    assert "--no-diarize" in argv and "--terms" in argv
    opts = box.ok("job_status", job_id=job["id"])["options"]
    assert {k: opts[k] for k in ("mode", "speakers", "lang", "prompt", "no_diarize")} == \
        {"mode": "headless", "speakers": 2, "lang": "ru", "prompt": "TkPhone", "no_diarize": True}
    assert "terms" not in opts  # the terms text is private: the job shows only how many


def test_transcribe_terms_path_and_path_rules(box):
    t = box.tmp / "terms.txt"
    t.write_text("RabbitMQ = ребіт\n", encoding="utf-8")
    jid = box.ok("transcribe_file", path=str(box.audio), terms_path=str(t))["id"]
    box.run(jid)
    assert "RabbitMQ" in box.ok("get_edit_request", job_id=jid)["terms"]
    ok, err = box.call("transcribe_file", path="/etc/hosts")
    assert not ok and err.startswith("HTTP 403")
    ok, err = box.call("transcribe_file", path=str(box.tmp / "missing.wav"))
    assert not ok and err.startswith("HTTP 404")
    ok, err = box.call("transcribe_file", path=str(box.audio), speakers=99)
    assert not ok and err.startswith("HTTP 422")


def test_status_list_and_wait(box):
    jid = box.ok("transcribe_file", path=str(box.audio))["id"]
    assert box.ok("job_status", job_id=jid)["queue_position"] == 0  # nobody ahead
    assert [j["id"] for j in box.ok("list_jobs", limit=0)] == [jid]  # limit clamped to 1
    box.sent.clear()
    assert box.ok("wait_for_job", job_id=jid, timeout_seconds=0)["status"] == "queued"  # returns at the deadline
    assert len(box.sent) == 2  # one poll before, one after the 3 s pause
    box.run(jid)
    v = box.ok("wait_for_job", job_id=jid)
    assert v["status"] == "done" and v["result"]["mode"] == "headless" and v["agent_edited"] is False


def test_transcript_formats_and_raw(box):
    jid = box.done_job()
    md = box.ok("get_transcript", job_id=jid)
    assert md["text"] == "# Транскрипція: call.wav\n\n_Модель: hybrid_\n\n**[00:00:00] Спікер 1** `uk`: добрий день" \
        "\n\n**[00:00:01] Спікер 2** `uk`: ну ну привіт"
    assert (md["total"], md["count"], md["next_offset"]) == (2, 2, None)
    assert box.ok("get_transcript", job_id=jid, format="txt")["text"] == \
        "[00:00:00] Спікер 1: добрий день\n[00:00:01] Спікер 2: ну ну привіт"
    assert box.ok("get_transcript", job_id=jid, format="srt")["text"].startswith("1\n00:00:01,000")
    j = box.ok("get_transcript", job_id=jid, format="json")
    assert j["meta"]["source"] == str(box.audio)
    assert [u["text"] for u in j["utterances"]] == ["добрий день", "ну ну привіт"]
    assert box.ok("get_transcript", job_id=jid, raw=True)["utterances"] == j["utterances"]


def test_edit_request_and_apply_edits(box):
    jid = box.done_job(terms="Asterisk\n")
    req = box.ok("get_edit_request", job_id=jid)
    assert req["rules"] == "follow the rules" and req["input_tsv"].startswith("0\tСпікер 1\tuk\tдобрий день")
    assert req["terms"] == "Asterisk\n" and req["low_confidence"] == "" and req["unclear"] == ""
    v = box.ok("apply_edits", job_id=jid, edits=[{"i": 1, "text": "привіт"}])
    assert v["applied"] == 1 and v["utterances"] == 2
    v = box.ok("apply_edits", job_id=jid, edits=[{"i": 0, "text": ""}])  # a second chunk: raw indices still
    assert v["utterances"] == 1
    assert box.ok("get_transcript", job_id=jid)["text"] == "# T\n\n**[00:00:00] Спікер 2** `uk`: привіт"
    assert [u["text"] for u in box.ok("get_transcript", job_id=jid, raw=True)["utterances"]] == \
        ["добрий день", "ну ну привіт"]
    assert box.ok("job_status", job_id=jid)["agent_edited"] is True
    # all-or-nothing: a bad index changes nothing and the error carries the pipeline's message
    ok, err = box.call("apply_edits", job_id=jid, edits=[{"i": 7, "text": "x"}])
    assert not ok and err.startswith("HTTP 422") and "indices" in err
    ok, err = box.call("apply_edits", job_id=jid, edits=[{"i": 0, "text": "x", "lang": "uk+en"}])
    assert not ok and err.startswith("HTTP 422")
    assert box.ok("get_transcript", job_id=jid)["text"] == "# T\n\n**[00:00:00] Спікер 2** `uk`: привіт"


def test_edit_tools_need_a_finished_job(box):
    jid = box.ok("transcribe_file", path=str(box.audio))["id"]
    for tool, args in (("get_transcript", {}), ("get_edit_request", {}),
                       ("apply_edits", {"edits": [{"i": 0, "text": "x"}]})):
        ok, err = box.call(tool, job_id=jid, **args)
        assert not ok and err == "HTTP 409: job is queued", (tool, err)


def test_rerun_with_hint(box):
    jid = box.done_job(terms="Asterisk\n")
    ok, err = box.call("rerun_with_hint", job_id=jid)
    assert not ok and "give prompt, terms, terms_path or options" in err
    assert not any(x[0] == "rerun" or x[1] == f"/jobs/{jid}/rerun" for x in box.sent)
    assert box.ok("rerun_with_hint", job_id=jid, prompt="TkPhone")["status"] == "queued"
    argv = box.run(jid)["argv"]
    assert "--prompt=TkPhone" in argv and "--terms" in argv  # keeps its terms
    box.ok("rerun_with_hint", job_id=jid, terms="")
    assert "--terms" not in box.run(jid)["argv"]


def test_cancel_job_never_purges(box):
    jid = box.ok("transcribe_file", path=str(box.audio))["id"]
    assert box.ok("cancel_job", job_id=jid)["status"] == "cancelled"
    assert box.sent[-1][:2] == (("DELETE", f"/jobs/{jid}") if box.mode == "http" else ("cancel", (jid,)))
    assert box.ok("job_status", job_id=jid)["status"] == "cancelled"


def test_job_ids_are_checked_before_any_request(box):
    for bad in ("x?purge=true", "../health", "ABCDEF012345", "0" * 13):
        for tool in ("job_status", "cancel_job", "get_transcript", "get_edit_request"):
            ok, err = box.call(tool, job_id=bad)
            assert not ok and "invalid job_id" in err
    assert box.sent == []
    ok, err = box.call("job_status", job_id="0" * 12)
    assert not ok and err.startswith("HTTP 404")


def test_api_key_is_sent_and_required(box, monkeypatch):
    monkeypatch.setattr(settings, "api_key", KEY)
    jid = box.ok("transcribe_file", path=str(box.audio))["id"]
    if box.mode == "http":  # rt-mcp sends the key; the mounted tools are already behind the Guard
        assert box.sent[-1][2] == f"Bearer {KEY}"
    assert box.ok("job_status", job_id=jid)["id"] == jid
    # the mounted /mcp/ sits behind the same Guard: no key, no MCP
    http = TestClient(box.app, base_url="http://127.0.0.1", client=("127.0.0.1", 9))
    assert http.post("/mcp/", json={}).status_code == 401
    assert http.post("/mcp/", json={}, headers={"Origin": "https://evil.example"}).status_code == 403


def test_server_down_is_a_tool_error(box, monkeypatch):
    if box.mode == "local":
        pytest.skip("rt-mcp only")
    monkeypatch.setattr(mcp_tools, "_jobs", None)
    def down():
        return httpx.AsyncClient(base_url="http://127.0.0.1:9", timeout=2)
    monkeypatch.setattr(mcp_tools, "_client", down)
    ok, err = box.call("platform_info")
    assert not ok and err.startswith("rt-server not reachable")


def test_jobs_are_the_admins(box):
    """The service checks the caller: a person's login (M3) must not reach /jobs through MCP."""
    from rt_server.service import Jobs, ServiceError
    from rt_server.users import Principal
    jobs = Jobs(box.jobs, box.worker, api.recs)
    person = Principal("ann@example.com", "user")
    for op, args in (("list", ()), ("get", ("0" * 12,)), ("cancel", ("0" * 12,)), ("transcript", ("0" * 12,))):
        with pytest.raises(ServiceError) as e:
            getattr(jobs, op)(person, *args)
        assert e.value.status == 403


def test_http_and_local_errors_read_the_same(box):
    jid = box.ok("transcribe_file", path=str(box.audio))["id"]
    ok, err = box.call("get_transcript", job_id=jid, format="md")
    assert (ok, err) == (False, "HTTP 409: job is queued")
    ok, err = box.call("apply_edits", job_id=jid, edits=[])
    assert not ok and err.startswith("HTTP 422")


def test_annotations_and_output_schemas():
    tools, _ = _list_tools()
    by = {t.name: t for t in tools}
    assert {n for n, t in by.items() if t.annotations.read_only_hint} == READ_ONLY
    assert by["cancel_job"].annotations.destructive_hint and by["rerun"].annotations.destructive_hint
    assert by["apply_edits"].annotations.destructive_hint is False
    assert all(t.output_schema for t in tools)  # every tool answers with structured content
    assert "next_offset" in by["get_transcript"].output_schema["properties"]
    assert not [n for n, t in by.items() if "ctx" in t.input_schema.get("properties", {})]


def test_list_jobs_is_structured(box):
    jid = box.ok("transcribe_file", path=str(box.audio))["id"]
    assert [j["id"] for j in box.ok("list_jobs")] == [jid]


def test_transcript_pages(box):
    jid = box.done_job()
    first = box.ok("get_transcript", job_id=jid, limit=1)
    assert (first["count"], first["next_offset"], first["total"]) == (1, 1, 2)
    assert first["text"].startswith("# Транскрипція") and first["text"].endswith("добрий день")
    second = box.ok("get_transcript", job_id=jid, offset=first["next_offset"], limit=1)
    assert second["text"] == "**[00:00:01] Спікер 2** `uk`: ну ну привіт" and second["next_offset"] is None
    assert box.ok("get_transcript", job_id=jid, offset=9)["count"] == 0
    j = box.ok("get_transcript", job_id=jid, format="json", offset=1)
    assert [u["text"] for u in j["utterances"]] == ["ну ну привіт"]
    raw = box.ok("get_transcript", job_id=jid, raw=True)
    assert raw["format"] == "json" and raw["raw"] is True


def test_long_transcript_pages_by_size(box):
    """A long meeting: no page over ~40k characters, every utterance read exactly once."""
    from rt_server import service
    jid = box.done_job()
    out = Path(box.jobs.get(jid)["out_dir"])
    line = "**[00:00:00] Спікер 1** `uk`: " + "слово " * 60
    (out / "transcript.md").write_text("# T\n\n" + "\n".join(f"{line}{i}\n" for i in range(2000)))
    seen, offset, pages = [], 0, 0
    while offset is not None:
        p = box.ok("get_transcript", job_id=jid, offset=offset)
        assert len(p["text"]) <= service.PAGE_CHARS + 100
        seen += [int(x.rsplit(" ", 1)[1]) for x in p["text"].split("\n\n") if x.startswith("**[")]
        offset, pages = p["next_offset"], pages + 1
    assert seen == list(range(2000)) and pages > 1


def test_wait_for_job_reports_progress(box):
    jid = box.ok("transcribe_file", path=str(box.audio))["id"]
    seen = []

    async def go():
        async def cb(progress, total, message):
            seen.append((progress, total, message))
        async with Client(mcp_tools.mcp) as c:
            return await c.call_tool("wait_for_job", {"job_id": jid, "timeout_seconds": 0}, progress_callback=cb)
    asyncio.run(go())
    assert seen and seen[0] == (0, 7, "queued, 0 job(s) ahead")


def test_progress_of_a_running_job():
    p = mcp_tools._progress
    assert p({"status": "running", "stage": {"stage": "asr", "turns": 12}}) == (4, "asr (12 speaker turns)")
    assert p({"status": "running"}) == (1, "starting")
    assert p({"status": "done"}) == (7, "done")


def test_rerun_with_options(box):
    jid = box.done_job()
    assert box.ok("rerun", job_id=jid, options={"speakers": 3})["options"]["speakers"] == 3
    assert "--speakers=3" in box.run(jid)["argv"]
    ok, err = box.call("rerun", job_id=jid, options={"speaker": 3})
    assert not ok and err.startswith("HTTP 422: options.speaker: Extra inputs are not permitted"), err


def test_transcript_resource_and_prompt(box):
    jid = box.done_job()

    async def go():
        async with Client(mcp_tools.mcp) as c:
            templates = (await c.list_resource_templates()).resource_templates
            res = await c.read_resource(f"rt://jobs/{jid}/transcript.md")
            prompt = await c.get_prompt("transcribe_and_read", {"path": "/x/call.m4a", "speakers": "2"})
            return templates, res, prompt
    templates, res, prompt = asyncio.run(go())
    assert [t.uri_template for t in templates] == ["rt://jobs/{job_id}/transcript.md"]
    assert res.contents[0].text.rstrip().endswith("ну ну привіт")
    text = prompt.messages[0].content.text
    assert "/x/call.m4a" in text and "speakers=2" in text and "next_offset" in text
