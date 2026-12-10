"""RT_PATH_MAP: parsing, prefix/traversal tricks, and that /jobs/from-path stays as strict as before."""
import sys

import pytest
from fastapi.testclient import TestClient

from rt_server import api, config, main
from rt_server.pathmap import PathMap, PathMapError

M = PathMap.parse("/Users/me/rt-work=/work ; /Users/me/rt-work/deep=/deep;/Users/me/Downloads/=/downloads/")


# ------------------------------------------------------------------ parsing
def test_parse_normalizes_and_orders_longest_first():
    assert M.pairs == (("/Users/me/rt-work/deep", "/deep"), ("/Users/me/Downloads", "/downloads"),
                       ("/Users/me/rt-work", "/work"))
    assert not PathMap.parse("") and not PathMap.parse(" ; ")


@pytest.mark.parametrize("spec", ["/a", "a=/b", "/a=b", "/a=", "=/b", "/a/../b=/c", "/a=/b/../c", "/=/x",
                                  "/x=/", "/a=/b;/a/=/c", "C:\\\\Users\\\\me=/work"])
def test_parse_rejects(spec):
    with pytest.raises(PathMapError):
        PathMap.parse(spec)


def test_bad_map_stops_settings(monkeypatch):
    monkeypatch.setenv("RT_PATH_MAP", "relative=/work")
    with pytest.raises(PathMapError):
        config.Settings()


# ------------------------------------------------------------------ client -> server
@pytest.mark.parametrize("client, server", [
    ("/Users/me/rt-work", "/work"),
    ("/Users/me/rt-work/a b/звіт.m4a", "/work/a b/звіт.m4a"),
    ("/Users/me/rt-work/deep/x.wav", "/deep/x.wav"),                 # longest prefix wins
    ("//Users/me/rt-work/./a//b.wav", "/work/a/b.wav"),              # lexical normalization
    ("/Users/me/Downloads/x.mp3", "/downloads/x.mp3"),
    ("/Users/me/rt-work/sub/../x.wav", "/work/x.wav"),               # '..' inside the folder is fine
])
def test_to_server_maps(client, server):
    assert M.to_server(client) == server


@pytest.mark.parametrize("client", [
    "/Users/me/rt-workshop/x.wav",           # prefix on a partial component
    "/Users/me/rt-work-old/x.wav",
    "/Users/me/rt-work/../secret.wav",       # normalized to /Users/me/secret.wav: not in the map
    "/Users/me/rt-work/../../../etc/passwd",
    "/Users/me/rt-wor",
    "/Users/me/RT-WORK/x.wav",               # case-sensitive
    "/work/x.wav",                           # already a server path
    "rt-work/x.wav",                         # relative: untouched (rejected later)
    "~/rt-work/x.wav",
])
def test_to_server_leaves_unmatched_unchanged(client):
    assert M.to_server(client) == client


def test_to_client_and_text():
    assert M.to_client("/work/a/b.wav") == "/Users/me/rt-work/a/b.wav"
    assert M.to_client("/deep/x") == "/Users/me/rt-work/deep/x"
    assert M.to_client("/workshop/x") == "/workshop/x"
    t = "error: cannot read /work/a.wav: bad | out=/data/jobs/1/out /work, /data/work/x /workshop/y"
    assert M.to_client_text(t) == ("error: cannot read /Users/me/rt-work/a.wav: bad | out=/data/jobs/1/out "
                                   "/Users/me/rt-work, /data/work/x /workshop/y")
    assert PathMap().to_client_text(t) == t


# ------------------------------------------------------------------ the endpoint
@pytest.fixture
def env(tmp_path, monkeypatch):
    work, outside = tmp_path / "work", tmp_path / "outside"
    work.mkdir(), outside.mkdir()
    (work / "a.wav").write_bytes(b"RIFF")
    (outside / "secret.wav").write_bytes(b"RIFF")
    (work / "link.wav").symlink_to(outside / "secret.wav")
    (work / "linkdir").symlink_to(outside)
    client_root = "/Users/me/rt-work"
    monkeypatch.setattr(config.settings, "allowed_dirs", [work.resolve()])
    monkeypatch.setattr(config.settings, "path_map",
                        PathMap.parse(f"{client_root}={work};/Users/me/elsewhere={outside}"))
    monkeypatch.setattr(api.worker.wake, "set", lambda: None)
    return TestClient(api.create_app(mount_mcp=False)), client_root, work, outside


def post(c, path):
    return c.post("/jobs/from-path", json={"path": path}, headers={"Host": "127.0.0.1:8765"})


def test_mapped_path_is_accepted(env):
    c, root, work, _ = env
    r = post(c, f"{root}/a.wav")
    assert r.status_code == 201, r.text
    assert api.store.get(r.json()["id"])["input"] == str((work / "a.wav").resolve())
    assert post(c, str(work / "a.wav")).status_code == 201          # server paths still work


@pytest.mark.parametrize("tail, code", [
    ("/../outside/secret.wav", 403),      # traversal out of the mapped folder
    ("/link.wav", 403),                   # symlink inside -> file outside
    ("/linkdir/secret.wav", 403),         # symlinked folder
    ("/missing.wav", 404),
])
def test_mapped_path_stays_strict(env, tail, code):
    c, root, _, _ = env
    r = post(c, root + tail)
    assert r.status_code == code, r.text


@pytest.mark.parametrize("path", ["/Users/me/rt-workshop/a.wav", "/Users/me/elsewhere/secret.wav",
                                  "/etc/passwd", "/nonexistent/x.wav"])
def test_unmapped_or_mapped_outside_is_403(env, path):
    c, *_ = env
    r = post(c, path)
    assert r.status_code == 403, r.text
    d = r.json()["detail"]
    assert "on the server machine" in d and "POST /jobs" in d and "RT_PATH_MAP" in d


def test_messages(env):
    c, root, work, _ = env
    d = post(c, f"{root}/missing.wav").json()["detail"]
    assert d.startswith(f"file not found on the server machine: {work}/missing.wav (mapped from {root}/missing.wav)")
    assert "multipart POST /jobs" in d
    assert post(c, "relative/a.wav").status_code == 422


def test_transcript_source_is_mapped_back(env):
    _, root, work, _ = env
    assert api._client_paths({"source": f"{work}/a.wav", "x": 1}) == {"source": f"{root}/a.wav", "x": 1}


# ------------------------------------------------------------------ bind refusal (item 8)
@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "::"])
def test_non_loopback_bind_without_key_is_refused(monkeypatch, host):
    monkeypatch.setattr(config.settings, "api_key", None)
    monkeypatch.setattr(sys, "argv", ["rt-server", "--host", host])
    monkeypatch.setattr(main.uvicorn, "run", lambda *a, **k: pytest.fail("must not start"))
    with pytest.raises(SystemExit) as e:
        main.main()
    msg = str(e.value)
    assert f"refusing to listen on {host} without RT_API_KEY" in msg
    assert "socat" in msg and "127.0.0.1:8765:8766" in msg
