"""The person's MCP tools (docs/design/mcp.md M4, people.py): an agent logged in as Ann uploads a
file, waits, reads the transcript in pages, reruns, manages terms lists and deletes; Bob's agent
sees none of it. Through the real login and /mcp/ (test_oauth), with a stand-in pipeline."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from rt_server import api, people as people_mod
from rt_server.config import settings
from test_oauth import PUBLIC, call, connect, http, run, srv  # noqa: F401  (srv: the fixture)
from test_transcript_pages import APPLY, PIPELINE, _exe

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg needed")


@pytest.fixture
def box(srv, tmp_path, monkeypatch):  # noqa: F811
    app, users, ann = srv
    monkeypatch.setattr(settings, "transcribe_cmd", _exe(tmp_path / "rt-transcribe", PIPELINE))
    monkeypatch.setattr(settings, "apply_cmd", _exe(tmp_path / "rt-apply-edits", APPLY))
    monkeypatch.setattr(api.worker.wake, "set", lambda: None)
    bob = "bob@example.com"
    users.add(bob, "correct horse battery")
    wav = tmp_path / "Планування.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=3", str(wav)], check=True)
    return app, users, ann, bob, wav


def work():
    """The worker's turn: run every queued job (the stand-in pipeline)."""
    while (job := api.store.claim_next()) is not None:
        api.worker._run_job(job)


async def upload(app, tok, wav, **kw):
    ok, up = await call(app, tok, "create_upload", {"file_name": wav.name, **kw})
    assert ok, up
    assert up["upload_url"].startswith(f"{PUBLIC}/uploads/") and up["max_bytes"] == people_mod.MAX_UPLOAD
    async with http(app) as c:
        r = await c.put(up["upload_url"].removeprefix(PUBLIC), content=wav.read_bytes())
        again = await c.put(up["upload_url"].removeprefix(PUBLIC), content=wav.read_bytes())
    assert r.status_code == 201, r.text
    assert again.status_code == 404  # one file per address
    return r.json()


def test_upload_wait_read_and_delete(box):
    app, users, ann, bob, wav = box

    async def go():
        _, a = await connect(app, ann)
        _, b = await connect(app, bob)
        a, b = a["access_token"], b["access_token"]
        me = await call(app, a, "whoami")
        rec = await upload(app, a, wav)
        code = rec["code"]
        listed = await call(app, a, "list_recordings", {"filter": "active"})
        not_ready = await call(app, a, "get_transcript", {"code": code})
        work()
        waited = await call(app, a, "wait_for_recording", {"code": code, "timeout_seconds": 5})
        page1 = await call(app, a, "get_transcript", {"code": code, "limit": 1})
        page2 = await call(app, a, "get_transcript", {"code": code, "offset": 1})
        js = await call(app, a, "get_transcript", {"code": code, "format": "json"})
        bobs = [await call(app, b, t, {"code": code}) for t in ("get_recording", "get_transcript", "delete_recording")]
        bob_list = await call(app, b, "list_recordings")
        gone = await call(app, a, "delete_recording", {"code": code})
        after = await call(app, a, "get_recording", {"code": code})
        return me, rec, listed, not_ready, waited, page1, page2, js, bobs, bob_list, gone, after
    me, rec, listed, not_ready, waited, page1, page2, js, bobs, bob_list, gone, after = run(app, go)
    assert me[1]["user"] == ann and me[1]["max_upload_mb"] == 200 and "quota" in me[1]
    assert rec["status"] == "queued" and rec["title"] == "Планування" and rec["origin"] == "upload"
    assert [r["code"] for r in listed[1]["items"]] == [rec["code"]]
    assert not not_ready[0] and "HTTP 409" in not_ready[1]
    assert waited[0] and waited[1]["status"] == "done"
    assert page1[1]["count"] == 1 and page1[1]["next_offset"] == 1 and page1[1]["text"].startswith("# Транскрипція")
    assert page2[1]["next_offset"] is None and page2[1]["text"].endswith("ну ну привіт")
    assert "source" not in js[1]["meta"] and [u["text"] for u in js[1]["utterances"]] == ["добрий день", "ну ну привіт"]
    for ok, err in bobs:  # Bob's agent: Ann's code does not exist for him
        assert not ok and "HTTP 404" in err
    assert bob_list[1]["items"] == []
    assert gone[1]["code"] == rec["code"] and gone[1]["deleted"] is True
    assert not after[0] and "HTTP 404" in after[1]


def test_rerun_with_terms_retry_and_cancel(box):
    app, users, ann, bob, wav = box

    async def go():
        _, a = await connect(app, ann)
        a = a["access_token"]
        put = await call(app, a, "put_terms", {"name": "work", "text": "RabbitMQ = ребіт\n# comment\nAsterisk\n"})
        lists = await call(app, a, "list_terms")
        body = await call(app, a, "get_terms", {"name": "work"})
        default = await call(app, a, "set_default_terms", {"name": "work"})
        rec = await upload(app, a, wav)  # takes the default list
        job = api.store.get(api.recs.by_code(rec["code"], ann)["job_id"])
        argv_terms = "--terms" in json.dumps(job["options"]) or (Path(job["out_dir"]).parent / "terms.txt").exists()
        busy = await call(app, a, "rerun", {"code": rec["code"], "speakers": 2})
        cancelled = await call(app, a, "cancel_recording", {"code": rec["code"]})
        retried = await call(app, a, "retry_recording", {"code": rec["code"]})
        work()
        rerun = await call(app, a, "rerun", {"code": rec["code"], "terms": "", "speakers": 3})
        work()
        out = Path(api.store.get(job["id"])["out_dir"])
        last = json.loads((out / "run.json").read_text())["argv"]
        nothing = await call(app, a, "rerun", {"code": rec["code"]})
        missing = await call(app, a, "rerun", {"code": rec["code"], "terms": "nope"})
        deleted = await call(app, a, "delete_terms", {"name": "work"})
        me = await call(app, a, "whoami")
        return put, lists, body, default, argv_terms, busy, cancelled, retried, rerun, last, nothing, missing, \
            deleted, me
    (put, lists, body, default, argv_terms, busy, cancelled, retried, rerun, last, nothing, missing,
     deleted, me) = run(app, go)
    assert put[1]["name"] == "work" and put[1]["terms"] == 2
    assert [x["name"] for x in lists[1]["lists"]] == ["work"]
    assert "RabbitMQ" in body[1]["result"] and default[1]["default_terms"] == "work"
    assert argv_terms  # the upload got the default list
    assert not busy[0] and "HTTP 409" in busy[1]  # still queued: no rerun
    assert cancelled[1]["status"] == "cancelled" and cancelled[1]["can_retry"]
    assert retried[1]["status"] == "queued"
    assert rerun[0] and rerun[1]["status"] == "queued"
    assert "--speakers=3" in last and "--terms" not in last  # terms "" = none
    assert not nothing[0] and "HTTP 422" in nothing[1]
    assert not missing[0] and "no terms list" in missing[1]
    assert deleted[1]["deleted"] and me[1]["default_terms"] is None  # no default pointing nowhere


def test_shared_copy_is_read_and_delete_only(box):
    app, users, ann, bob, wav = box
    from rt_server.housekeeping import deliver_shares

    async def go():
        _, a = await connect(app, ann)
        _, b = await connect(app, bob)
        a, b = a["access_token"], b["access_token"]
        rec = await upload(app, a, wav)
        work()
        orig = api.recs.by_code(rec["code"], ann)
        api.recs.add_share(orig["id"], bob, ann)
        deliver_shares(orig, api.store.get(orig["job_id"]), api.recs, api.store)
        shared = await call(app, b, "list_recordings", {"filter": "shared"})
        code = shared[1]["items"][0]["code"]
        read = await call(app, b, "get_transcript", {"code": code})
        rerun = await call(app, b, "rerun", {"code": code, "speakers": 2})
        retry = await call(app, b, "retry_recording", {"code": code})
        drop = await call(app, b, "delete_recording", {"code": code})
        still = await call(app, a, "get_recording", {"code": rec["code"]})
        return code, rec, shared, read, rerun, retry, drop, still
    code, rec, shared, read, rerun, retry, drop, still = run(app, go)
    assert code != rec["code"] and shared[1]["items"][0]["shared_by"] == ann
    assert read[0] and read[1]["text"].endswith("ну ну привіт")
    assert not rerun[0] and "shared copy" in rerun[1]
    assert not retry[0] and "shared copy" in retry[1]
    assert drop[1]["deleted"] and still[0]  # Bob's copy goes, Ann's recording stays


def test_editing_hides_the_raw_text(box, monkeypatch):
    app, users, ann, bob, wav = box
    monkeypatch.setattr(api.recs, "editing", True)

    async def go():
        _, a = await connect(app, ann)
        a = a["access_token"]
        rec = await upload(app, a, wav)
        work()
        got = await call(app, a, "get_recording", {"code": rec["code"]})
        text = await call(app, a, "get_transcript", {"code": rec["code"]})
        return got, text
    got, text = run(app, go)
    assert got[1]["status"] == "editing"
    assert not text[0] and "HTTP 409" in text[1] and "editing" in text[1]


def test_upload_limits(box, monkeypatch):
    app, users, ann, bob, wav = box
    monkeypatch.setattr(people_mod, "MAX_UPLOAD", 1000)
    monkeypatch.setattr(people_mod, "UPLOAD_TTL", -1)  # expired at once

    async def go():
        _, a = await connect(app, ann)
        a = a["access_token"]
        ok, up = await call(app, a, "create_upload", {"file_name": "x.wav"})
        async with http(app) as c:
            expired = await c.put(up["upload_url"].removeprefix(PUBLIC), content=b"x")
            unknown = await c.put("/uploads/" + "x" * 43, content=b"x")
        monkeypatch.setattr(people_mod, "UPLOAD_TTL", 900)
        ok, up = await call(app, a, "create_upload", {"file_name": "x.wav"})
        async with http(app) as c:
            big = await c.put(up["upload_url"].removeprefix(PUBLIC), content=wav.read_bytes())
        monkeypatch.setattr(settings, "quota_hours", 0.0001)
        api.recs.add_usage(ann, 3600)
        over = await call(app, a, "create_upload", {"file_name": "x.wav"})
        return expired, unknown, big, over
    expired, unknown, big, over = run(app, go)
    assert expired.status_code == 404 and unknown.status_code == 404
    assert big.status_code == 413
    assert api.recs.page(ann, "all", 0, 10)[1] == 0  # nothing half-made is left
    assert not over[0] and "HTTP 429" in over[1]


def test_tools_without_rt_public_url_do_not_exist(tmp_path, monkeypatch):
    for k, v in {"data_dir": tmp_path / "d", "public_url": "", "client_ip_header": "x-real-ip",
                 "extra_hosts": ["rt.example"]}.items():
        monkeypatch.setattr(settings, k, v)
    app = api.create_app(mount_mcp=True)

    async def go():
        async with http(app) as c:
            return (await c.put("/uploads/" + "x" * 43, content=b"x")).status_code
    assert asyncio.run(go()) == 404
