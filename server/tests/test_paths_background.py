import os
import sys

from rt_server import background, paths


def test_read_env_file(tmp_path):
    f = tmp_path / "env"
    f.write_bytes("\ufeffRT_API_KEY=abc\n# comment\nexport HF_TOKEN='hf x'\nRT_ALLOWED_DIRS=\"C:\\\\a;D:\\\\b\"\n"
                  "bad key=1\n=nokey\nRT_EMPTY=\n  SPACED = v  \n".encode("utf-8"))
    assert paths.read_env_file(f) == {"RT_API_KEY": "abc", "HF_TOKEN": "hf x", "RT_ALLOWED_DIRS": "C:\\\\a;D:\\\\b",
                                      "RT_EMPTY": "", "SPACED": "v"}
    assert paths.read_env_file(tmp_path / "missing") == {}


def test_windows_folders(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "WINDOWS", True)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert paths.config_dir() == tmp_path / "Roaming" / "rt-transcriptor"
    assert paths.default_data_dir() == tmp_path / "Local" / "rt-transcriptor"


def test_posix_folders(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "WINDOWS", False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert paths.config_dir() == tmp_path / "cfg" / "rt-transcriptor"


def test_background_loads_env_and_logs(monkeypatch, tmp_path):
    cfg, data = tmp_path / "cfg", tmp_path / "data"
    (cfg).mkdir()
    (cfg / "env").write_text("RT_TEST_FROM_FILE=file\nRT_TEST_PRESET=file\n", encoding="utf-8")
    monkeypatch.setattr(background, "config_dir", lambda: cfg)
    monkeypatch.setenv("RT_DATA_DIR", str(data))
    monkeypatch.setenv("RT_TEST_PRESET", "env")          # the environment wins over the file
    monkeypatch.delenv("RT_TEST_FROM_FILE", raising=False)
    (data).mkdir()
    (data / "server.log").write_bytes(b"x" * (background.LOG_MAX + 1))  # forces rotation
    seen = {}
    import rt_server.main as m
    monkeypatch.setattr(m, "main", lambda: seen.update(file=os.environ["RT_TEST_FROM_FILE"],
                                                        preset=os.environ["RT_TEST_PRESET"], argv=list(sys.argv)) or
                        print("server output", flush=True))
    out, err = sys.stdout, sys.stderr
    try:
        monkeypatch.setattr(sys, "argv", ["pythonw", "--junk"])
        background.main()
    finally:
        sys.stdout.close()
        sys.stdout, sys.stderr = out, err
    assert seen == {"file": "file", "preset": "env", "argv": ["pythonw"]}
    assert (data / "server.log.1").stat().st_size == background.LOG_MAX + 1
    log = (data / "server.log").read_text(encoding="utf-8")
    assert "rt-server (background) starting" in log and "server output" in log
