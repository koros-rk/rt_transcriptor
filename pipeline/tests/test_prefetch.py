"""rt-prefetch: what each platform fetches, and the offline --check on an empty cache."""
import pytest

from rt_pipeline import prefetch


def test_plan_per_platform():
    mac = prefetch.plan("mac", llm=True)
    assert ("hf", "mlx-community/whisper-large-v3-turbo") in mac and ("hf", prefetch.MAC_LLM) in mac
    lin = prefetch.plan("linux", llm=False)
    assert ("whisper", "turbo") in lin and not any(k == "gguf" for k, _ in lin)
    assert ("gguf", prefetch.LINUX_LLM) in prefetch.plan("linux", llm=True)
    for p in (mac, lin):
        assert ("hf", "pyannote/speaker-diarization-community-1") in p


def test_check_fails_on_empty_cache(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")  # main(--check) sets it; restored after the test
    monkeypatch.setattr(prefetch, "fetch", lambda kind, name, token: (_ for _ in ()).throw(FileNotFoundError(name)))
    with pytest.raises(SystemExit) as e:
        prefetch.main(["--check"])
    assert e.value.code == 1 and "not cached" in capsys.readouterr().err


def test_download_needs_token(monkeypatch):
    from rt_pipeline import util
    monkeypatch.setattr(util, "get_token", lambda: None)
    with pytest.raises(SystemExit, match="no Hugging Face token"):
        prefetch.main([])
