"""Public API: users and sessions, the Guard's public/admin split, recordings from the
extension (chunks -> assembled file -> pipeline job), and the 14-day retention.

The app is used without its lifespan, so no worker runs the pipeline: job states are set by
hand where a test needs a finished transcript."""

import shutil
import subprocess
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from rt_server import api
from rt_server import users as users_mod
from rt_server.config import settings

PW = "correct horse battery"
EXT = {"Origin": "chrome-extension://abcdefghijklmnop"}
PROXY = {"X-Forwarded-For": "203.0.113.7"}

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg needed")


@pytest.fixture(scope="module")
def app():
    return api.create_app(mount_mcp=False)


@pytest.fixture
def client(app):
    return TestClient(app, base_url="http://127.0.0.1")


def _user(prefix="u"):
    name = f"{prefix}{uuid.uuid4().hex[:8]}"
    api.users.add(name, PW)
    return name


def _login(client, name, **h):
    r = client.post("/auth/login", json={"user": name, "password": PW}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _auth(tok):
    return {"Authorization": f"Bearer {tok['access_token']}"}


def test_login_refresh_rotation_and_reuse_detection(client, monkeypatch):
    monkeypatch.setattr(users_mod, "REUSE_GRACE", 0.0)  # the grace period has its own test
    name = _user()
    tok = _login(client, name)
    assert client.get("/me", headers=_auth(tok)).json()["user"] == name
    new = client.post("/auth/refresh", json={"refresh_token": tok["refresh_token"]}).json()
    assert new["access_token"] != tok["access_token"]
    # the spent refresh token comes back: every session of the user is revoked
    assert client.post("/auth/refresh", json={"refresh_token": tok["refresh_token"]}).status_code == 401
    assert client.get("/me", headers=_auth(new)).status_code == 401


def test_wrong_password_locks_the_user_not_others(client):
    name, other = _user(), _user()
    for _ in range(5):
        r = client.post("/auth/login", json={"user": name, "password": "wrong password!!"},
                        headers={"X-Forwarded-For": "198.51.100.9"})
        assert r.status_code == 401
    r = client.post("/auth/login", json={"user": name, "password": PW})
    assert r.status_code == 429  # locked even with the right password
    assert client.post("/auth/login", json={"user": "nobody-" + name, "password": PW}).status_code == 401
    _login(client, other)


def test_logout_and_password_change_revoke(client):
    name = _user()
    a, b = _login(client, name), _login(client, name)
    assert client.post("/auth/logout", headers=_auth(a)).status_code == 200
    assert client.get("/me", headers=_auth(a)).status_code == 401
    assert client.get("/me", headers=_auth(b)).status_code == 200
    api.users.set_password(name, PW + "!")
    assert client.get("/me", headers=_auth(b)).status_code == 401


def test_guard_public_vs_admin(client, monkeypatch):
    tok = _login(client, _user())
    # through the proxy only the public routes exist
    assert client.get("/jobs", headers=PROXY).status_code == 404
    assert client.get("/jobs", headers={**PROXY, **_auth(tok)}).status_code == 404
    assert client.get("/recordings", headers=PROXY).status_code == 401
    assert client.get("/recordings", headers={**PROXY, **_auth(tok)}).status_code == 200
    # the admin key is not accepted through the proxy
    monkeypatch.setattr(settings, "api_key", "admin-key-123")
    assert client.get("/recordings", headers={**PROXY, "Authorization": "Bearer admin-key-123"}).status_code == 401
    assert client.get("/recordings?all=true", headers={"Authorization": "Bearer admin-key-123"}).status_code == 200
    # extension origins: public routes only
    assert client.get("/recordings", headers={**EXT, **_auth(tok)}).status_code == 200
    assert client.get("/jobs", headers={**EXT, "Authorization": "Bearer admin-key-123"}).status_code == 403
    assert client.get("/me", headers={"Origin": "https://evil.example", **_auth(tok)}).status_code == 403


@pytest.fixture(scope="module")
def webm(tmp_path_factory):
    p = tmp_path_factory.mktemp("a") / "tone.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=25",
                    "-c:a", "libopus", "-b:a", "48k", "-f", "webm", str(p)], check=True)
    return p.read_bytes()


def _upload(client, tok, data, n=6, platform="meet"):
    rid = client.post("/recordings", json={"platform": platform, "meeting_id": "abc-defg-hij"},
                      headers={**EXT, **_auth(tok)}).json()["id"]
    step = len(data) // n + 1
    parts = [data[i:i + step] for i in range(0, len(data), step)]
    order = list(range(len(parts)))[::-1] + [0]  # out of order and one repeat
    for i in order:
        r = client.put(f"/recordings/{rid}/chunks/{i}", content=parts[i], headers=_auth(tok))
        assert r.status_code == 204, r.text
    return rid, len(parts)


def test_recording_flow(client, webm):
    name = _user()
    tok = _login(client, name)
    rid, n = _upload(client, tok, webm)
    assert client.post(f"/recordings/{rid}/finish", json={"chunks": n}, headers=_auth(tok)).status_code == 202
    api.housekeeper.tick()
    rec = client.get(f"/recordings/{rid}", headers=_auth(tok)).json()
    assert rec["status"] == "queued" and rec["job_id"], rec
    assert 24 <= rec["duration"] <= 26
    job = api.store.get(rec["job_id"])
    assert job["user"] == name and job["options"]["mode"] == "headless"
    # transcript only when the job is done
    assert client.get(f"/recordings/{rid}/transcript", headers=_auth(tok)).status_code == 409
    out = api.jobs_out(job) if hasattr(api, "jobs_out") else __import__("pathlib").Path(job["out_dir"])
    (out / "transcript.md").write_text("# hi\n", encoding="utf-8")
    api.store.update(job["id"], status="done", finished=time.time())
    r = client.get(f"/recordings/{rid}/transcript?format=md", headers=_auth(tok))
    assert r.status_code == 200 and r.text.startswith("# hi")
    assert client.get(f"/recordings/{rid}", headers=_auth(tok)).json()["expires_at"]
    assert client.get(f"/recordings/{rid}/audio", headers=_auth(tok)).status_code == 200
    # another user sees nothing
    other = _login(client, _user())
    assert client.get(f"/recordings/{rid}", headers=_auth(other)).status_code == 404
    assert client.delete(f"/recordings/{rid}", headers=_auth(other)).status_code == 404
    assert rid not in [x["id"] for x in client.get("/recordings", headers=_auth(other)).json()]
    # delete removes the recording and its job
    assert client.delete(f"/recordings/{rid}", headers=_auth(tok)).status_code == 200
    assert api.store.get(job["id"]) is None and not api.recs.dir(rid).exists()


def test_missing_packets_are_waited_for_then_recorded(client, webm):
    tok = _login(client, _user())
    rid, n = _upload(client, tok, webm, n=6)
    client.post(f"/recordings/{rid}/finish", json={"chunks": n + 2}, headers=_auth(tok))
    api.housekeeper.tick()
    assert api.recs.get(rid)["status"] == "assembling"  # waits for the 2 late packets
    api.housekeeper.tick(now=time.time() + 11 * 60)
    rec = client.get(f"/recordings/{rid}", headers=_auth(tok)).json()
    assert rec["status"] == "queued" and "missing_packets:2" in rec["warnings"]


def test_limits(client, webm):
    tok = _login(client, _user())
    big = b"x" * (2 * 1024 * 1024 + 1)
    rid = client.post("/recordings", json={"platform": "zoom"}, headers=_auth(tok)).json()["id"]
    assert client.put(f"/recordings/{rid}/chunks/0", content=big, headers=_auth(tok)).status_code == 413
    assert client.put(f"/recordings/{rid}/chunks/99999", content=b"x", headers=_auth(tok)).status_code == 422
    for _ in range(2):
        client.post("/recordings", json={"platform": "zoom"}, headers=_auth(tok))
    assert client.post("/recordings", json={"platform": "zoom"}, headers=_auth(tok)).status_code == 429
    assert client.post("/recordings", json={"platform": "teams"}, headers=_auth(tok)).status_code == 422


def test_retention_deletes_old_recordings_and_jobs(client, webm, monkeypatch, tmp_path):
    tok = _login(client, _user())
    rid, n = _upload(client, tok, webm)
    client.post(f"/recordings/{rid}/finish", json={"chunks": n}, headers=_auth(tok))
    api.housekeeper.tick()
    jid = api.recs.get(rid)["job_id"]
    api.store.update(jid, status="done", finished=time.time() - 15 * 86400)
    f = tmp_path / "old.wav"
    f.write_bytes(b"x")
    old = api.store.create(f, "old.wav", {})  # a job made directly through /jobs
    api.store.update(old["id"], status="failed", finished=time.time() - 20 * 86400)
    fresh = api.store.create(f, "new.wav", {})
    api.store.update(fresh["id"], status="done", finished=time.time() - 86400)
    api.recs.set_meta("retention_since", str(time.time() - 30 * 86400))  # not a fresh upgrade
    api.housekeeper.retention(time.time())
    assert api.recs.get(rid) is None and api.store.get(jid) is None and api.store.get(old["id"]) is None
    assert api.store.get(fresh["id"]) is not None


def test_webhooks_signed_and_in_order(client, webm, monkeypatch):
    import http.server
    import json as _json
    import threading as _th

    from rt_server.notify import sign
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append((self.headers["X-RT-Timestamp"], self.headers["X-RT-Signature"], body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    _th.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(api.notifier, "url", f"http://127.0.0.1:{srv.server_port}/hook")
    monkeypatch.setattr(api.notifier, "secret", "hook-secret")
    tok = _login(client, _user())
    rid, n = _upload(client, tok, webm)
    client.post(f"/recordings/{rid}/finish", json={"chunks": n}, headers=_auth(tok))
    api.housekeeper.tick()
    jid = api.recs.get(rid)["job_id"]
    api.store.update(jid, status="done", finished=time.time())
    api.housekeeper.tick()
    api.housekeeper.tick()  # no second transcript_ready
    for _ in range(50):
        if len(got) >= 3:
            break
        time.sleep(0.1)
    srv.shutdown()
    events = [_json.loads(b)["event"] for _, _, b in got]
    assert events == ["recording_started", "recording_ready", "transcript_ready"], events
    for ts, sig, body in got:
        assert sig == sign("hook-secret", ts, body)
        assert _json.loads(body)["recording_id"] == rid


def test_late_packets_reopen_a_recording_the_server_closed(client, webm):
    """The laptop is offline for more than 6 h: what arrived is transcribed, then the rest comes."""
    tok = _login(client, _user())
    rid = client.post("/recordings", json={"platform": "meet"}, headers=_auth(tok)).json()["id"]
    step = len(webm) // 4 + 1
    parts = [webm[i:i + step] for i in range(0, len(webm), step)]
    for i in (0, 1):
        client.put(f"/recordings/{rid}/chunks/{i}", content=parts[i], headers=_auth(tok))
    api.housekeeper.tick(now=time.time() + 7 * 3600)
    rec = api.recs.get(rid)
    assert rec["status"] == "queued" and "not_finished_by_client" in rec["warnings"]
    first_job, short = rec["job_id"], rec["duration"]
    for i in (2, 3):
        assert client.put(f"/recordings/{rid}/chunks/{i}", content=parts[i], headers=_auth(tok)).status_code == 204
    assert api.store.get(first_job) is None  # the transcript of half a meeting is gone
    r = client.post(f"/recordings/{rid}/finish", json={"chunks": 4, "reason": "call_end"}, headers=_auth(tok))
    assert r.status_code == 202, r.text
    api.housekeeper.tick()
    rec = api.recs.get(rid)
    assert rec["status"] == "queued" and rec["warnings"] == [] and rec["duration"] > short + 5
    assert rec["end_reason"] == "call_end" and not (api.recs.dir(rid) / "chunks").exists()
    # a recording the client did finish stays closed
    assert client.put(f"/recordings/{rid}/chunks/4", content=b"x", headers=_auth(tok)).status_code == 409


def test_recording_is_cut_at_the_limit_not_lost(client, webm, monkeypatch):
    from rt_server import recordings
    monkeypatch.setattr(recordings, "MAX_DURATION", 10)
    monkeypatch.setattr(recordings, "CUT_SLACK", 2)
    tok = _login(client, _user())
    rid, n = _upload(client, tok, webm)
    client.post(f"/recordings/{rid}/finish", json={"chunks": n, "reason": "limit"}, headers=_auth(tok))
    api.housekeeper.tick()
    rec = api.recs.get(rid)
    assert rec["status"] == "queued" and "cut_at_limit" in rec["warnings"] and 11 <= rec["duration"] <= 12.5
    assert client.get("/me", headers=_auth(tok)).json()["limits"]["recording_seconds"] == 7200


@pytest.mark.parametrize("audio,warned", [({"remote": 0, "mic": 1, "webaudio": 0}, True),
                                          ({"remote": 0, "mic": 1, "webaudio": 1}, False), (None, False)])
def test_only_the_own_microphone_gives_a_warning(client, webm, audio, warned):
    tok = _login(client, _user())
    rid, n = _upload(client, tok, webm)
    client.post(f"/recordings/{rid}/finish", json={"chunks": n, "audio": audio}, headers=_auth(tok))
    api.housekeeper.tick()
    assert ("no_remote_audio" in api.recs.get(rid)["warnings"]) is warned


def test_recording_by_its_short_code(client):
    ann, bob = _user(), _user()
    rec = api.recs.create_upload(ann, "a")
    tok = _auth(_login(client, ann))
    r = client.get(f"/recordings/by-code/{rec['code'].lower()}", headers=tok)
    assert r.status_code == 200 and r.json()["id"] == rec["id"] and r.json()["code"] == rec["code"]
    assert client.get(f"/recordings/{rec['id']}", headers=tok).json()["code"] == rec["code"]
    other = _auth(_login(client, bob))
    assert client.get(f"/recordings/by-code/{rec['code']}", headers=other).status_code == 404
