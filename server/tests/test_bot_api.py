"""/bot/*: access only with the bot's key and never through the proxy, sign-up with the owner's
approval, recordings of one person invisible to another, independent copies, uploads, events."""
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rt_server import api
from rt_server.config import settings
from rt_server.jobs import drop_remote_call  # noqa: F401  (import check)

KEY = "b" * 40
OWNER, ANNA, BOB = 1001, 2002, 3003
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg needed")


@pytest.fixture
def box(tmp_path, monkeypatch):
    from rt_server.housekeeping import Housekeeper
    from rt_server.jobs import JobStore, Worker
    from rt_server.recordings import RecordingStore
    from rt_server.users import UserStore
    for k, v in {"data_dir": tmp_path, "bot_key": KEY, "bot_admins": (OWNER,), "quota_hours": 20.0}.items():
        monkeypatch.setattr(settings, k, v)
    jobs = JobStore(settings.db_path)
    recs = RecordingStore(settings.db_path, settings.recordings_dir)
    users = UserStore(settings.users_db_path)
    worker = Worker(jobs)
    hk = Housekeeper(jobs, worker, recs, users)
    for k, v in {"store": jobs, "recs": recs, "users": users, "worker": worker, "housekeeper": hk}.items():
        monkeypatch.setattr(api, k, v)
    b = Box()
    b.jobs, b.recs, b.users, b.hk = jobs, recs, users, hk
    b.http = TestClient(api.create_app(mount_mcp=False), base_url="http://127.0.0.1", client=("127.0.0.1", 1))
    return b


class Box:
    def call(self, tg, method, path, ok=True, **kw):
        r = self.http.request(method, "/bot" + path, headers={"X-RT-Bot-Key": KEY, "X-RT-Telegram": str(tg), **kw.pop("headers", {})}, **kw)
        if ok:
            assert r.is_success, f"{r.status_code} {r.text}"
            return r.json() if "json" in r.headers["content-type"] else r.text
        return r.status_code, r.json()["detail"]

    def join(self, tg, email):
        self.call(tg, "POST", "/signup", json={"email": email, "name": "N"})
        if tg != OWNER:
            self.call(OWNER, "POST", f"/admin/signups/{tg}", json={"approve": True})

    def events(self):
        ev = self.http.get("/bot/events?wait=0", headers={"X-RT-Bot-Key": KEY}).json()
        self.http.post("/bot/events/ack", headers={"X-RT-Bot-Key": KEY}, json=[e["id"] for e in ev])
        return [(e["event"], e["to"], e["data"]) for e in ev]

    def upload(self, tg, path, name="Розмова.mp3"):
        from urllib.parse import quote
        return self.call(tg, "POST", "/files", content=Path(path).read_bytes(), headers={"X-File-Name": quote(name)})

    def finish(self, rid, status="done"):
        job = self.jobs.get(self.recs.get(rid)["job_id"])
        out = Path(job["out_dir"])
        u = [{"speaker": "Спікер 1", "start": 0, "end": 1, "lang": "uk+en", "text": "привіт"}]
        (out / "transcript.txt").write_text("[00:00:00] Спікер 1: привіт\n")
        (out / "transcript.json").write_text(json.dumps({"source": "/x", "speakers": 1, "utterances": u}))
        self.jobs.update(job["id"], status=status, finished=time.time())
        self.hk.tick()


@pytest.fixture
def mp3(tmp_path):
    p = tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=3", str(p)], check=True)
    return p


def test_only_the_bot_gets_in(box):
    h = {"X-RT-Bot-Key": KEY, "X-RT-Telegram": "1"}
    assert box.http.get("/bot/me", headers=h).json()["state"] == "new"
    for bad in ({**h, "X-RT-Bot-Key": "x"}, {"X-RT-Telegram": "1"}, {**h, "X-Real-IP": "1.2.3.4"}, {**h, "X-Forwarded-For": "1.2.3.4"},
                {**h, "Origin": "http://127.0.0.1"}):
        assert box.http.get("/bot/me", headers=bad).status_code == 404
    far = TestClient(box.http.app, base_url="http://127.0.0.1", client=("10.0.0.9", 1))  # the private network
    assert far.get("/bot/me", headers=h).status_code == 200


def test_signup_needs_the_owner(box):
    assert box.call(ANNA, "POST", "/signup", ok=False, json={"email": "not an email"}) == (422, "bad_email")
    assert box.call(ANNA, "POST", "/signup", json={"email": " Anna+x@Example.com ", "name": "Anna"})["state"] == "pending"
    assert box.call(ANNA, "GET", "/recordings", ok=False) == (403, "no_account")
    assert box.call(BOB, "POST", "/signup", ok=False, json={"email": "anna+x@example.com"}) == (409, "email_taken")
    assert box.call(ANNA, "POST", f"/admin/signups/{ANNA}", ok=False, json={"approve": True})[0] == 404
    (ev, to, data), = box.events()
    assert ev == "access_request" and to == [OWNER] and data["email"] == "anna+x@example.com"
    box.call(OWNER, "POST", f"/admin/signups/{ANNA}", json={"approve": True})
    assert box.events() == [("account_approved", [ANNA], {})]
    cred = box.call(ANNA, "POST", "/password")
    r = box.http.post("/auth/login", json={"user": "Anna+X@example.com", "password": cred["password"]})
    assert r.status_code == 200 and len(cred["password"]) == 20
    box.call(BOB, "POST", "/signup", json={"email": "bob@example.com"})
    box.call(OWNER, "POST", f"/admin/signups/{BOB}", json={"approve": False})
    assert box.call(BOB, "POST", "/signup", ok=False, json={"email": "bob2@example.com"}) == (403, "rejected")
    assert box.call(OWNER, "POST", "/signup", json={"email": "owner@example.com"})["state"] == "active"
    box.call(OWNER, "POST", "/admin/users", json={"name": "anna+x@example.com", "disabled": True})
    assert box.call(ANNA, "GET", "/recordings", ok=False) == (403, "disabled")


def test_upload_to_copy(box, mp3):
    box.join(ANNA, "anna@example.com")
    box.join(OWNER, "owner@example.com")
    rec = box.upload(ANNA, mp3)
    assert rec["title"] == "Розмова" and rec["status"] == "queued" and 2.9 < rec["duration"] < 3.2
    rid = rec["id"]
    assert box.call(ANNA, "GET", "/recordings?filter=active")["total"] == 1
    for tg in (OWNER, ):  # not even the owner of the server
        assert box.call(tg, "GET", f"/recordings/{rid}", ok=False) == (404, "not_found")
        assert box.call(tg, "GET", f"/recordings/{rid}/transcript", ok=False) == (404, "not_found")
    # shared before it is ready, with a person who has no account yet
    assert box.call(ANNA, "POST", f"/recordings/{rid}/share", json={"email": "Bob@example.com"}) == {"email": "bob@example.com", "ready": False}
    box.events()
    box.finish(rid)
    assert [(e, to) for e, to, _ in box.events()] == [("transcript_ready", [ANNA])]
    box.join(BOB, "bob@example.com")
    (copy,) = box.call(BOB, "GET", "/recordings?filter=shared")["items"]
    assert copy["id"] != rid and copy["shared_by"] == "anna@example.com" and copy["title"] == "Розмова"
    # both act on their own copy only
    box.call(BOB, "PATCH", f"/recordings/{copy['id']}", json={"title": "Моя"})
    assert box.call(ANNA, "GET", f"/recordings/{rid}")["title"] == "Розмова"
    assert box.call(ANNA, "GET", f"/recordings/{rid}")["languages"] == ["en", "uk"]
    assert box.call(ANNA, "GET", f"/recordings/{rid}")["expires_at"] == copy["expires_at"]
    box.call(ANNA, "DELETE", f"/recordings/{rid}")
    assert "привіт" in box.call(BOB, "GET", f"/recordings/{copy['id']}/transcript")
    # and the copy can be passed on; a second copy for the same person is not made
    box.events()
    for _ in range(2):
        assert box.call(BOB, "POST", f"/recordings/{copy['id']}/share", json={"email": "owner@example.com"})["ready"]
    (e,) = box.events()
    assert e[0] == "transcript_ready" and e[1] == [OWNER] and e[2]["shared_by"] == "bob@example.com"
    assert box.call(BOB, "GET", "/me")["quota"]["used_hours"] == 0


def test_bad_files(box, mp3, tmp_path):
    box.join(ANNA, "anna@example.com")
    secret = tmp_path / "secret.mp3"
    secret.write_bytes(mp3.read_bytes())
    lists = {"a.m3u8": f"#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\n{secret}\n#EXT-X-ENDLIST\n", "b.txt": f"ffconcat version 1.0\nfile '{secret}'\n"}
    for name, text in lists.items():
        (tmp_path / name).write_text(text)
        with pytest.raises(AssertionError, match="bad_file"):
            box.upload(ANNA, tmp_path / name, name)
    still = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=1", "-c:v", "mpeg4", str(still)], check=True)
    with pytest.raises(AssertionError, match="no_audio"):
        box.upload(ANNA, still)
    assert box.call(ANNA, "GET", "/recordings")["total"] == 0 and list(settings.recordings_dir.iterdir()) == []


def test_limits(box, mp3):
    box.join(ANNA, "anna@example.com")
    ids = [box.upload(ANNA, mp3)["id"] for _ in range(3)]
    with pytest.raises(AssertionError, match="queue_full"):
        box.upload(ANNA, mp3)
    for i in ids:
        box.finish(i)
        box.call(ANNA, "DELETE", f"/recordings/{i}")
    assert box.recs.used_seconds("anna@example.com") > 8  # deleting does not give the hours back
    box.recs.add_usage("anna@example.com", 20 * 3600)
    with pytest.raises(AssertionError, match="quota"):
        box.upload(ANNA, mp3)
    box.join(OWNER, "owner@example.com")
    box.recs.add_usage("owner@example.com", 99 * 3600)
    assert box.upload(OWNER, mp3)


def test_retry_expiry_and_leaving(box, mp3):
    box.join(ANNA, "anna@example.com")
    rid = box.upload(ANNA, mp3)["id"]
    box.events()
    box.finish(rid, "failed")
    assert box.events() == [("failed", [ANNA], {"recording_id": rid})]
    assert box.call(ANNA, "GET", f"/recordings/{rid}")["retry"]
    assert box.call(ANNA, "POST", f"/recordings/{rid}/retry")["status"] == "queued"
    box.finish(rid)
    assert [e[0] for e in box.events()] == ["transcript_ready"]
    box.hk.retention(time.time() + 13.5 * 86400)
    assert [(e, d) for e, _, d in box.events()] == [("expiring", {"count": 1})]
    box.hk.retention(time.time() + 13.6 * 86400)
    assert box.events() == []  # told once
    box.call(ANNA, "POST", "/events", json={"event": "delete_message", "after": 0, "data": {"message": 5}})
    assert box.events() == [("delete_message", [ANNA], {"message": 5})]
    box.call(ANNA, "DELETE", "/me")
    assert box.call(ANNA, "GET", "/me")["state"] == "new"
    box.hk.tick()
    assert box.recs.list(None) == [] and not any(settings.jobs_dir.iterdir())
