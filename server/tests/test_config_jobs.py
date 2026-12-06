import importlib

from rt_server import config, jobs


def test_pipeline_argv_windows_uses_python_directly(monkeypatch, tmp_path):
    (tmp_path / "python.exe").write_text("")
    monkeypatch.setattr(config, "WINDOWS", True)
    monkeypatch.setattr(config, "PIPELINE_BIN", tmp_path)
    monkeypatch.delenv("RT_TRANSCRIBE_CMD", raising=False)
    s = config.Settings()
    assert s.pipeline_argv == [str(tmp_path / "python.exe"), "-m", "rt_pipeline.cli"]
    monkeypatch.setenv("RT_TRANSCRIBE_CMD", "custom")
    assert config.Settings().pipeline_argv == [config.Settings().transcribe_cmd]


def test_pipeline_argv_posix(monkeypatch):
    monkeypatch.setattr(config, "WINDOWS", False)
    s = config.Settings()
    assert s.pipeline_argv == [s.transcribe_cmd]


def test_is_pipeline_matches_both_forms(monkeypatch):
    monkeypatch.setattr(jobs, "command_line", lambda pid: {1: "C:\\rt\\python.exe -m rt_pipeline.cli in.wav",
                                                           2: "/x/.venv/bin/rt-transcribe in.wav",
                                                           3: "notepad.exe", 4: ""}[pid])
    assert [jobs._is_pipeline(p) for p in (1, 2, 3, 4)] == [True, True, False, False]
