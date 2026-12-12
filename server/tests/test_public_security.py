"""Public API under attack and under bad luck: login limits, untrusted uploads, races between
the API, the housekeeper and the worker, retention on an upgraded installation."""

import shutil
import subprocess
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from rt_server import api, config, housekeeping, jobs, recordings, users
from rt_server.config import settings

PW = "correct horse battery"
BAD = "wrong horse battery"
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg needed")


@pytest.fixture(scope="module")
def client():  # the peer is loopback, as behind Caddy
    return TestClient(api.create_app(mount_mcp=False), base_url="http://127.0.0.1", client=("127.0.0.1", 5))


@pytest.fixture(scope="module")
def webm():
    return subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=5", "-c:a", "libopus",
                           "-f", "webm", "-"], capture_output=True, check=True).stdout


def ip():
    return f"2001:db8:{uuid.uuid4().hex[:4]}:{uuid.uuid4().hex[:4]}::1"


def user(role="user"):
    name = "s" + uuid.uuid4().hex[:8]
    api.users.add(name, PW, role)
    return name


def login(c, name, pw=PW, addr=None):
    return c.post("/auth/login", json={"user": name, "password": pw}, headers={"X-Forwarded-For": addr or ip()})


def auth(tok):
    return {"Authorization": "Bearer " + tok["access_token"]}


@pytest.fixture
def h(client):
    return auth(login(client, user()).json())


def record(c, h, *packets, n=None, finish=True):
    rid = c.post("/recordings", json={"platform": "meet"}, headers=h).json()["id"]
    for seq, data in packets:
        assert c.put(f"/recordings/{rid}/chunks/{seq}", content=data, headers=h).status_code == 204
    if finish:
        assert c.post(f"/recordings/{rid}/finish", json={"chunks": n or len(packets)}, headers=h).status_code == 202
    return rid


# ------------------------------------------------------------------ login
def test_unknown_and_known_names_answer_the_same(client):
    known = [login(client, user_, BAD).status_code for user_ in [user()] * 7]
    ghost = [login(client, g, BAD).status_code for g in ["ghost" + uuid.uuid4().hex[:6]] * 7]
    assert known == ghost == [401] * 5 + [429] * 2


def test_parallel_guesses_do_not_exceed_the_limit(client):
    name, got = user(), []
    ts = [threading.Thread(target=lambda: got.append(login(client, name, BAD).status_code)) for _ in range(20)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert got.count(401) == 5 and got.count(429) == 15


def test_client_part_of_forwarded_for_is_not_trusted(client):
    real = "198.51.100.77"
    codes = [login(client, f"n{uuid.uuid4().hex[:6]}", BAD, f"9.9.9.{i}, {real}").status_code for i in range(25)]
    assert codes == [401] * 20 + [429] * 5


def test_ipv6_is_limited_per_64():
    assert users._ip_key("2001:db8:1:2:aaaa::1") == users._ip_key("2001:db8:1:2:bbbb::2") == "2001:db8:1:2::/64"
    assert users._ip_key("::ffff:192.0.2.1") == "192.0.2.1" and users._ip_key("testclient") == "testclient"


def test_lock_is_bounded_and_admin_can_lift_it(client, tmp_path, monkeypatch):
    us = users.UserStore(tmp_path / "u.sqlite")
    us.add("bob", PW)
    clock = {"t": 1e9}
    monkeypatch.setattr(users.time, "time", lambda: clock["t"])
    waits = []
    for i in range(8):
        for k in range(5):
            with pytest.raises(users.AuthError):
                us.login("bob", BAD, f"10.{i}.{k}.1")
        with us._conn() as c:
            waits.append(c.execute("select until from login_locks").fetchone()[0] - clock["t"])
        clock["t"] += waits[-1] + 1
    assert waits[:3] == [900, 1800, 3600] and max(waits) == users.LOCK_MAX
    for k in range(5):
        with pytest.raises(users.AuthError):
            us.login("bob", BAD, f"10.9.{k}.1")
    us.set_password("bob", PW + "2")
    assert us.login("bob", PW + "2", "10.1.1.1")["user"] == "bob"


def test_password_rules_and_old_hash_format():
    with pytest.raises(ValueError):
        api.users.add("x" + uuid.uuid4().hex[:6], "a" * 257)  # /auth/login would refuse it
    with pytest.raises(ValueError):
        api.users.add("admin", PW)
    salt = b"s" * 16
    old = f"scrypt${salt.hex()}${users._scrypt(PW, salt, *users.SCRYPT_V0)}"
    assert users._check_password(PW, old) and not users._check_password(BAD, old)


def test_refresh_retry_after_a_lost_answer(client, monkeypatch):
    a = login(client, user()).json()
    r1 = client.post("/auth/refresh", json={"refresh_token": a["refresh_token"]}).json()
    r2 = client.post("/auth/refresh", json={"refresh_token": a["refresh_token"]})  # answer 1 was lost
    assert r2.status_code == 200
    assert client.get("/me", headers=auth(r1)).status_code == client.get("/me", headers=auth(r2.json())).status_code == 200
    # logout ends every branch of the login, and the grace period does not revive it
    assert client.post("/auth/logout", headers=auth(r2.json())).status_code == 200
    assert client.get("/me", headers=auth(r1)).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": a["refresh_token"]}).status_code == 401


# ------------------------------------------------------------------ guard
def test_extension_origin_is_never_the_local_admin(client, h):
    ext = {"Origin": "chrome-extension://someotherextension"}
    assert client.get("/recordings?all=true", headers=ext).status_code == 401
    assert client.get("/recordings", headers={**ext, **h}).status_code == 200


@pytest.mark.parametrize("header", api.PROXY_HEADERS)
def test_any_proxy_header_hides_admin_routes(client, header):
    assert client.get("/jobs", headers={header: "x"}).status_code == 404
    assert client.get("/recordings", headers={header: "x"}).status_code == 401


def test_json_body_limit(client, h):
    big = b'{"user": "a", "password": "' + b"x" * 70_000 + b'"}'
    js = {"Content-Type": "application/json"}
    assert client.post("/auth/login", content=big, headers=js).status_code == 413
    assert client.post("/auth/login", content=iter([big[:40_000], big[40_000:]]), headers=js).status_code == 413
    assert client.post("/recordings", content=big, headers={**js, **h}).status_code == 413


# ------------------------------------------------------------------ uploads
def test_oversized_client_info_is_refused(client, h):
    r = client.post("/recordings", json={"platform": "meet", "client": {"x": "y" * 5000}}, headers=h)
    assert r.status_code == 422
    assert client.get("/recordings", headers=h).status_code == 200
    api.housekeeper.tick()


def test_playlists_are_not_opened(client, h, tmp_path, monkeypatch):
    calls = []
    real = subprocess.run
    monkeypatch.setattr(recordings.subprocess, "run", lambda cmd, **k: calls.append(cmd) or real(cmd, **k))
    rid = record(client, h, (0, b"#EXTM3U\n#EXTINF:7,\nfile:///etc/hosts\n#EXT-X-ENDLIST\n"))
    api.housekeeper.tick()
    rec = client.get(f"/recordings/{rid}", headers=h).json()
    assert rec["status"] == "failed" and rec["error"] == "not a WebM recording" and not calls
    # damaged WebM: forced demuxer, and no server paths in the answer
    rid = record(client, h, (0, recordings.EBML + b"garbage" * 50))
    api.housekeeper.tick()
    rec = client.get(f"/recordings/{rid}", headers=h).json()
    assert rec["status"] == "failed" and rec["error"] == "cannot read the received audio"
    assert calls and all(cmd[cmd.index("-i") - 2:cmd.index("-i")] == ["-f", "matroska"] for cmd in calls)


def test_size_limit_uses_fresh_numbers(client, h, webm, monkeypatch):
    rid = record(client, h, (0, b"x" * 600), finish=False)
    stale = api.recs.get(rid)
    monkeypatch.setattr(recordings, "MAX_BYTES", 1000)
    api.recs.put_chunk(stale, 1, b"x" * 300)
    with pytest.raises(recordings.RecError) as e:  # the stale record still says 600 bytes
        api.recs.put_chunk(stale, 2, b"x" * 300)
    assert e.value.status == 413


def test_idle_recordings_do_not_block_new_ones(client, h):
    ids = [client.post("/recordings", json={"platform": "meet"}, headers=h).json()["id"] for _ in range(3)]
    assert client.post("/recordings", json={"platform": "meet"}, headers=h).status_code == 429
    api.recs.update(ids[0], created=time.time() - 3600)  # that browser crashed an hour ago
    assert client.post("/recordings", json={"platform": "meet"}, headers=h).status_code == 201


def test_full_disk_refuses_new_recordings(client, h, monkeypatch):
    monkeypatch.setattr(recordings, "MIN_FREE", 1 << 62)
    assert client.post("/recordings", json={"platform": "meet"}, headers=h).status_code == 507


def test_job_error_details_are_for_admins(client, h, webm):
    rid = record(client, h, (0, webm))
    api.housekeeper.tick()
    api.store.update(api.recs.get(rid)["job_id"], status="failed", finished=time.time(), error="/srv/secret | Traceback")
    assert client.get(f"/recordings/{rid}", headers=h).json()["error"] == "transcription failed"
    assert "Traceback" in client.get(f"/recordings/{rid}").json()["error"]  # local admin


# ------------------------------------------------------------------ housekeeping and races
def test_missing_packet_is_found_by_number(client, h, webm):
    rid = record(client, h, (0, webm), (5, b"stray"), n=2)  # packet 1 is missing
    api.housekeeper.tick()
    assert api.recs.get(rid)["status"] == "assembling"


def test_one_bad_recording_does_not_stop_the_rest(client, h, webm, monkeypatch):
    bad, good = record(client, h, (0, webm)), record(client, h, (0, webm))
    real = housekeeping.assemble

    def flaky(d, *a):
        if bad in str(d):
            raise subprocess.TimeoutExpired("ffmpeg", 600)
        return real(d, *a)
    monkeypatch.setattr(housekeeping, "assemble", flaky)
    api.housekeeper.tick()
    assert api.recs.get(good)["status"] == "queued" and api.recs.get(bad)["status"] == "assembling"
    for _ in range(housekeeping.ASSEMBLY_TRIES):
        api.housekeeper.tick()
    assert api.recs.get(bad)["status"] == "failed"


def test_delete_during_assembly_leaves_nothing(client, h, webm, monkeypatch):
    rid = record(client, h, (0, webm))
    before = {j["id"] for j in api.store.list(500)}
    real = housekeeping.assemble

    def deleted_meanwhile(*a):
        info = real(*a)
        assert client.delete(f"/recordings/{rid}", headers=h).status_code == 200
        return info
    monkeypatch.setattr(housekeeping, "assemble", deleted_meanwhile)
    api.housekeeper.tick()
    assert {j["id"] for j in api.store.list(500)} == before
    assert api.recs.get(rid) is None and not api.recs.dir(rid).exists()


def test_interrupted_delete_is_completed(client, h, webm, monkeypatch):
    rid = record(client, h, (0, webm))
    api.housekeeper.tick()
    jid = api.recs.get(rid)["job_id"]
    with monkeypatch.context() as m:
        m.setattr(api.worker, "wait_released", lambda *a: False)  # the pipeline does not stop in time
        assert client.delete(f"/recordings/{rid}", headers=h).status_code == 200
    assert client.get(f"/recordings/{rid}", headers=h).status_code == 404
    assert rid not in [r["id"] for r in client.get("/recordings", headers=h).json()]
    with pytest.raises(recordings.RecError):
        api.recs.put_chunk({"id": rid}, 1, b"late")
    api.housekeeper.tick()
    assert api.recs.get(rid) is None and api.store.get(jid) is None and not api.recs.dir(rid).exists()


def test_purged_job_does_not_keep_the_audio(client, h, webm):
    rid = record(client, h, (0, webm))
    api.housekeeper.tick()
    assert client.delete(f"/jobs/{api.recs.get(rid)['job_id']}?purge=true").status_code == 200
    api.housekeeper.tick()
    assert client.get(f"/recordings/{rid}", headers=h).json()["status"] == "failed"
    api.housekeeper.retention(time.time() + 15 * 86400)
    assert api.recs.get(rid) is None


def test_wait_released_sees_a_job_before_its_process_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "data_dir", tmp_path)
    store = jobs.JobStore(tmp_path / "jobs.sqlite")
    w = jobs.Worker(store)
    jid = store.create(tmp_path / "a.wav", "a.wav", {})["id"]
    gate, reached = threading.Event(), threading.Event()
    monkeypatch.setattr(w, "_run_job", lambda job: (reached.set(), gate.wait(5)))
    w.start()
    assert reached.wait(5) and w.current is None
    assert not w.wait_released(jid, timeout=0.5)
    gate.set()
    assert w.wait_released(jid, timeout=5)
    w.shutdown()


# ------------------------------------------------------------------ retention
def test_upgrade_does_not_delete_existing_jobs_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    store = jobs.JobStore(tmp_path / "jobs.sqlite")
    recs = recordings.RecordingStore(tmp_path / "jobs.sqlite", tmp_path / "recordings")
    hk = housekeeping.Housekeeper(store, jobs.Worker(store), recs, users.UserStore(tmp_path / "u.sqlite"))
    now = time.time()
    mine = store.create(tmp_path / "a", "a", {})["id"]
    theirs = store.create(tmp_path / "b", "b", {}, user="bob")["id"]
    for j in (mine, theirs):
        store.update(j, status="done", finished=now - 100 * 86400)
    hk.retention(now)
    assert store.get(mine) and store.get(theirs) is None
    hk.retention(now + 13 * 86400)
    assert store.get(mine)
    hk.retention(now + 15 * 86400)
    assert store.get(mine) is None and not (settings.jobs_dir / mine).exists()


def test_rerun_job_survives_retention(tmp_path):
    f = tmp_path / "a"
    jid = api.store.create(f, "a", {})["id"]
    api.store.update(jid, status="done", finished=1.0)
    assert jid in api.store.finished_before(time.time())
    api.store.update(jid, status="queued", finished=None)  # re-queued between the list and the delete
    assert not api.store.delete_expired(jid, time.time()) and api.store.get(jid)
    api.store.delete(jid)
