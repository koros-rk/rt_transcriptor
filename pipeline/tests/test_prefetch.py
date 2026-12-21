"""rt-prefetch: what each platform fetches, and the offline --check on an empty cache."""
import pytest

from rt_pipeline import prefetch


def test_plan_per_platform():
    mac = prefetch.plan("mac", llm=True)
    assert ("hf", "mlx-community/whisper-large-v3-turbo") in mac and ("hf", prefetch.MAC_LLM) in mac
    lin = prefetch.plan("linux", llm=False)
    assert ("hf", prefetch.GIGAAM) in lin and ("hf", prefetch.GIGAAM) not in mac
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
    monkeypatch.setattr(prefetch, "cached", lambda name: False)
    with pytest.raises(SystemExit, match="no Hugging Face token"):
        prefetch.main([])


def test_no_token_needed_when_the_gated_model_is_cached(monkeypatch, capsys):
    from rt_pipeline import util
    monkeypatch.setattr(util, "get_token", lambda: None)
    monkeypatch.setattr(prefetch, "cached", lambda name: name == prefetch.DIAR_MODEL)
    monkeypatch.setattr(prefetch, "fetch", lambda kind, name, token: f"/cache/{name}")
    prefetch.main([])
    assert "/cache/pyannote" in capsys.readouterr().out


@pytest.mark.parametrize("offline", ["1", "0"])
def test_diarization_without_token_only_offline(tmp_path, monkeypatch, offline):
    """A server with cached models and HF_HUB_OFFLINE=1 transcribes without any token."""
    from rt_pipeline import diarize, util
    monkeypatch.setattr(diarize, "get_token", lambda: None)
    monkeypatch.setattr(diarize, "DIAR_CACHE", tmp_path / "diar")  # not the user's cache
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setenv("HF_HUB_OFFLINE", offline)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF" + offline.encode())
    ran = []

    def run(cmd, check, env):
        ran.append(env)
        wav.with_suffix(".diar.json").write_text('{"exclusive": [[0, 1, "A"]], "regular": []}')
    monkeypatch.setattr(diarize.subprocess, "run", run)
    import inspect
    kw = {"overlap": False} if "overlap" in inspect.signature(diarize.diarize).parameters else {}
    if offline == "1":
        assert diarize.diarize(wav, "cpu", None, None, None, **kw) == [(0, 1, "A")]
        assert "HF_TOKEN" not in ran[0]
    else:
        with pytest.raises(util.PipelineError if hasattr(util, "PipelineError") else Exception, match="No Hugging Face token"):
            diarize.diarize(wav, "cpu", None, None, None, **kw)
