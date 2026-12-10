from rt_server import config, jobs


def test_default_pipeline_paths_are_posix(monkeypatch):
    monkeypatch.delenv("RT_TRANSCRIBE_CMD", raising=False)
    monkeypatch.delenv("RT_APPLY_CMD", raising=False)
    s = config.Settings()
    assert s.transcribe_cmd == str(config.PIPELINE_BIN / "rt-transcribe")
    assert s.apply_cmd == str(config.PIPELINE_BIN / "rt-apply-edits")
    assert config.PIPELINE_BIN.name == "bin"


def test_no_windows_leftovers():
    import importlib.util
    for mod in ("rt_server.background", "rt_server.paths"):
        assert importlib.util.find_spec(mod) is None
    assert not hasattr(config, "WINDOWS") and not hasattr(config.Settings, "pipeline_argv")


def test_is_pipeline(monkeypatch):
    monkeypatch.setattr(jobs, "command_line", lambda pid: {2: "/x/.venv/bin/rt-transcribe in.wav",
                                                           3: "/usr/bin/vim", 4: ""}[pid])
    assert [jobs._is_pipeline(p) for p in (2, 3, 4)] == [True, False, False]
