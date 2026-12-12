"""RT_PIPELINE=modal: the job survives a server restart, cancel reaches a call nobody watches,
model mode is refused, and a hosted proxy that is not on loopback is never taken for the admin."""
import json
import sys
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rt_server import api, config, jobs, main, users

STUB = r'''
import json, os, pathlib, signal, sys, time
log = pathlib.Path(__file__).with_name("calls.txt")
def note(s): log.open("a").write(s + "\n")
cf = pathlib.Path(os.environ["RT_CALL_FILE"])
if "--cancel" in sys.argv:
    note("cancel " + json.loads(cf.read_text())["call_id"]); cf.unlink(); sys.exit(0)
out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
def hup(*_): note("detach"); os._exit(75)
def term(*_): note("term"); cf.unlink(); os._exit(143)
signal.signal(signal.SIGHUP, hup); signal.signal(signal.SIGTERM, term)
if cf.exists():
    note("resume " + json.loads(cf.read_text())["call_id"]); cf.unlink()
    (out / "transcript.json").write_text("{}"); sys.exit(0)
cf.write_text(json.dumps({"key": "k", "call_id": "fc-1"})); note("start"); time.sleep(60)
'''


@pytest.fixture
def remote(tmp_path, monkeypatch):
    stub = tmp_path / "stub.py"
    stub.write_text(STUB)
    exe = tmp_path / "rt-transcribe-modal"
    exe.write_text(f"#!/bin/sh\nexec {sys.executable} {stub} \"$@\"\n")
    exe.chmod(0o755)
    for k, v in {"transcribe_cmd": str(exe), "pipeline": "modal", "data_dir": tmp_path / "data"}.items():
        monkeypatch.setattr(config.settings, k, v)
    return tmp_path


def _until(cond, s=10.0):
    end = time.time() + s
    while time.time() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError("timeout")


def _calls(p: Path) -> list[str]:
    f = p / "calls.txt"
    return f.read_text().splitlines() if f.exists() else []


def _worker(tmp):
    store = jobs.JobStore(tmp / "jobs.sqlite")
    w = jobs.Worker(store)
    return store, w


def test_restart_detaches_and_resumes(remote):
    store, w = _worker(remote)
    jid = store.create(remote / "a.webm", "a.webm", {})["id"]
    w.start()
    _until(lambda: _calls(remote) == ["start"])
    w.shutdown()
    assert store.get(jid)["status"] == "queued" and _calls(remote)[-1] == "detach"
    store, w = _worker(remote)
    w.start()
    _until(lambda: store.get(jid)["status"] == "done")
    w.shutdown()
    assert _calls(remote) == ["start", "detach", "resume fc-1"]


def test_killed_server_resumes_first(remote):
    store, _ = _worker(remote)
    a = store.create(remote / "a.webm", "a", {})
    b = store.create(remote / "b.webm", "b", {})
    store.claim_next()
    jobs.call_file(a["out_dir"]).write_text(json.dumps({"key": "k", "call_id": "fc-9"}))
    store, _ = _worker(remote)  # the same database after a crash
    assert store.get(a["id"])["status"] == "queued" and store.claim_next()["id"] == a["id"]
    store, _ = _worker(remote)  # crashed before the call file was written: as before
    jobs.call_file(a["out_dir"]).unlink()
    store.claim_next()
    store, _ = _worker(remote)
    assert store.get(a["id"])["status"] == "failed" or store.get(b["id"])["status"] == "failed"


def test_cancel_running_and_unwatched(remote):
    store, w = _worker(remote)
    jid = store.create(remote / "a.webm", "a", {})["id"]
    w.start()
    _until(lambda: _calls(remote) == ["start"])
    assert w.cancel(jid) and w.wait_released(jid)
    assert _calls(remote) == ["start", "term"] and store.get(jid)["status"] == "cancelled"
    w.shutdown()
    store, w = _worker(remote)
    job = store.create(remote / "b.webm", "b", {})
    jobs.call_file(job["out_dir"]).write_text(json.dumps({"key": "k", "call_id": "fc-2"}))
    w.cancel(job["id"])
    assert _calls(remote)[-1] == "cancel fc-2" and not jobs.call_file(job["out_dir"]).exists()


def test_model_mode_is_refused(remote):
    c = TestClient(api.create_app(mount_mcp=False), base_url="http://127.0.0.1", client=("127.0.0.1", 1))
    r = c.post("/jobs", files={"file": ("a.wav", b"x")}, data={"options": '{"mode": "model"}'})
    assert r.status_code == 422 and "Modal" in r.text
    assert c.post("/recordings", json={"platform": "meet", "options": {"mode": "model"}}).status_code == 422


def test_hosted_proxy(monkeypatch):
    monkeypatch.setattr(config.settings, "client_ip_header", "cf-connecting-ip")
    monkeypatch.setattr(config.settings, "api_key", "k" * 20)
    monkeypatch.setattr(config.settings, "extra_hosts", ["rt.example.com"])
    app = api.create_app(mount_mcp=False)
    out = TestClient(app, base_url="https://rt.example.com", client=("10.1.2.3", 1))
    key = {"Authorization": "Bearer " + "k" * 20}
    assert out.get("/health").json() == {"status": "ok"}
    for path in ("/jobs", "/docs", "/mcp/"):  # even with the key and without any proxy header
        assert out.get(path, headers=key).status_code == 404
    assert out.get("/me", headers=key).status_code == 401
    seen = []
    monkeypatch.setattr(api.users, "login", lambda u, p, ip: seen.append(ip) or {})
    out.post("/auth/login", json={"user": "u", "password": "p"},
             headers={"CF-Connecting-IP": "203.0.113.9", "X-Forwarded-For": "1.1.1.1, 10.0.0.1"})
    assert seen == ["203.0.113.9"]
    local = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1))
    assert local.get("/jobs", headers=key).status_code == 200


def test_init_user(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "data_dir", tmp_path)
    name, pw = "u" + uuid.uuid4().hex[:6], "correct horse battery"
    monkeypatch.setenv("RT_INIT_USER", name)
    monkeypatch.setenv("RT_INIT_PASSWORD_HASH", users.make_hash(pw))
    main.init_user()
    us = users.UserStore(config.settings.users_db_path)
    assert us.login(name, pw, "1.2.3.4")["access_token"]
    us.set_password(name, "another long password")
    main.init_user()  # a restart does not bring the first password back
    assert us.login(name, "another long password", "1.2.3.4")
    monkeypatch.setenv("RT_INIT_USER", "other")
    monkeypatch.setenv("RT_INIT_PASSWORD_HASH", "plain text")
    with pytest.raises(SystemExit):
        main.init_user()
