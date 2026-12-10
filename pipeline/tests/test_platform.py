import sys

import pytest

from rt_pipeline import platforms, util
from rt_pipeline.platforms.base import NotSupported, Platform


@pytest.fixture(autouse=True)
def fresh():
    platforms.get_platform.cache_clear()
    util.get_token.cache_clear()
    yield
    platforms.get_platform.cache_clear()
    util.get_token.cache_clear()


def test_env_override(monkeypatch):
    monkeypatch.setenv("RT_PLATFORM", "linux")
    p = platforms.get_platform()
    assert type(p).__name__ == "LinuxPlatform" and p.implemented is True


@pytest.mark.parametrize("name", ["amiga", "windows", "win32", "mac-intel"])
def test_unsupported_platform(monkeypatch, name):
    # Windows was dropped (2026-12-10): no platform class, a clear refusal instead
    monkeypatch.setenv("RT_PLATFORM", name)
    with pytest.raises(NotSupported, match="Windows is not supported"):
        platforms.get_platform()


def test_windows_module_removed():
    import importlib.util
    assert importlib.util.find_spec("rt_pipeline.platforms.windows") is None


@pytest.mark.skipif(sys.platform != "darwin", reason="mac profile")
def test_mac_profile(monkeypatch):
    monkeypatch.delenv("RT_PLATFORM", raising=False)
    p = platforms.get_platform()
    assert (p.name, p.vendor, p.torch_device, p.diar_device) == ("mac", "apple", "mps", "mps")
    d = p.describe(full=True)
    assert {"gpu", "packages", "ffmpeg", "models"} <= d.keys()
    assert "torch" in d["packages"] and d["models"]["pyannote/speaker-diarization-community-1"]
    # the short form (server /health) keeps the old keys
    assert {"platform", "implemented", "diar_device", "default_asr", "asr_backends", "default_llm",
            "llms"} <= p.describe().keys()


def test_diar_device_defaults_to_torch_device():
    class P(Platform):
        torch_device = "cuda"
        asr_backends = make_backend = load_llm = lambda *a, **k: None
    assert P().diar_device == "cuda"


def test_token_env_file_off_mac(tmp_path, monkeypatch):
    for v in ("HF_TRANSCRIPTION_TOKEN", "HF_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("HF_HOME", str(tmp_path / "nohf"))
    monkeypatch.setattr(util.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(util.sys, "platform", "linux")
    assert util.get_token() is None
    util.get_token.cache_clear()
    (tmp_path / ".config" / "rt-transcriptor").mkdir(parents=True)
    (tmp_path / ".config" / "rt-transcriptor" / "env").write_text("# c\nRT_API_KEY=k\nHF_TRANSCRIPTION_TOKEN='hf_x'\n")
    assert util.get_token() == "hf_x"


def test_linux_profile_and_router(monkeypatch):
    from rt_pipeline.backends.hybrid import Hybrid
    from rt_pipeline.backends.openai_whisper_backend import TorchWhisper
    from rt_pipeline.platforms import linux
    linux._torch_profile.cache_clear()
    monkeypatch.setenv("RT_PLATFORM", "linux")
    monkeypatch.setenv("RT_GPU_PROFILE", "rocm")
    p = platforms.get_platform()
    assert (p.profile, p.vendor, p.torch_device, p.diar_device) == ("rocm", "amd", "cuda", "cuda")
    be = p.make_backend("hybrid")
    with pytest.raises(NotSupported, match="no pinned GGUF"):
        p.load_llm("gemma3-12b")
    assert isinstance(be, Hybrid) and not be.isolate and be.alt == "parakeet-uk"
    assert isinstance(be.w, TorchWhisper) and be.w.dev == "cuda" and be.w.fp16
    d = p.describe(full=True)
    assert d["gpu"]["profile"] == "rocm" and d["models"]["llama.cpp"]
    assert d["models"]["openai-whisper:turbo"] and d["llms"] == ["qwen3.5-9b"]
    linux._torch_profile.cache_clear()


def test_env_file_token_with_bom(tmp_path, monkeypatch):
    for v in ("HF_TRANSCRIPTION_TOKEN", "HF_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("HF_HOME", str(tmp_path / "nohf"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(util.sys, "platform", "linux")
    assert util.config_dir() == tmp_path / "cfg" / "rt-transcriptor"
    util.config_dir().mkdir(parents=True)
    # an editor may write a BOM: the first key must still be found
    (util.config_dir() / "env").write_bytes("\ufeffHF_TRANSCRIPTION_TOKEN=hf_bom\n".encode("utf-8"))
    assert util.get_token() == "hf_bom"


def test_local_edit_refuses_unpinned_model(monkeypatch, tmp_path, capsys):
    from rt_pipeline import local_edit
    monkeypatch.delenv("RT_ALLOW_UNPINNED", raising=False)
    monkeypatch.setattr(local_edit, "edit_transcript", lambda *a: pytest.fail("must not run"))
    with pytest.raises(SystemExit):
        local_edit.main([str(tmp_path), "--model", "someone/random-llm"])
    assert "not a known/pinned model" in capsys.readouterr().err
