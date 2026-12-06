"""TorchWhisper against a fake `whisper` module (the real one is a Linux / Windows dependency)."""

import sys
import types

import numpy as np
import pytest
import torch

from rt_pipeline.backends import openai_whisper_backend as ow
from rt_pipeline.config import WHISPER_CHECKPOINTS, WHISPER_DIR

PIN = WHISPER_CHECKPOINTS["turbo"]


class FakeModel:
    def modules(self):
        return []

    def __init__(self):
        self.dims = types.SimpleNamespace(n_mels=128)
        self.device, self.dtype, self.mel = None, torch.float32, None

    def to(self, dev):
        self.device = dev
        return self

    def half(self):
        self.dtype = torch.float16
        return self

    def eval(self):
        return self

    def detect_language(self, mel):
        self.mel = mel
        return None, {"uk": 0.5, "ru": 0.3, "en": 0.1, "pl": 0.1}


@pytest.fixture
def fake_whisper(monkeypatch):
    calls = {}
    w = types.ModuleType("whisper")
    w._MODELS = {"turbo": f"https://example.invalid/models/{PIN}/large-v3-turbo.pt"}

    def load_model(name, device=None, download_root=None):
        calls["load"] = (name, device, download_root)
        return FakeModel()

    def transcribe(model, audio, **kw):
        calls["transcribe"] = kw
        return {"segments": [{"text": " привіт", "no_speech_prob": 0.01, "avg_logprob": -0.1}]}

    w.load_model, w.transcribe = load_model, transcribe
    audio = types.ModuleType("whisper.audio")
    audio.N_FRAMES = 3000
    audio.log_mel_spectrogram = lambda a, n_mels: torch.zeros(n_mels, 10)
    audio.pad_or_trim = lambda mel, n: torch.nn.functional.pad(mel, (0, n - mel.shape[-1]))
    w.audio = audio
    monkeypatch.setitem(sys.modules, "whisper", w)
    monkeypatch.setitem(sys.modules, "whisper.audio", audio)
    return w, calls


def test_lang_probs_renormalised_fp32_cpu(fake_whisper):
    _, calls = fake_whisper
    be = ow.TorchWhisper("turbo", device="cpu")
    p = be.lang_probs(np.zeros(16000, dtype=np.float32), ["uk", "ru", "en"])
    assert p == pytest.approx({"uk": 0.5 / 0.9, "ru": 0.3 / 0.9, "en": 0.1 / 0.9})
    assert calls["load"] == ("turbo", "cpu", str(WHISPER_DIR))
    assert be.model.dtype == torch.float32 and be.model.mel.shape == (128, 3000)
    assert be.model.mel.dtype == torch.float32


def test_transcribe_fields(fake_whisper):
    _, calls = fake_whisper
    be = ow.TorchWhisper("turbo", device="cuda")
    segs = be.transcribe(np.zeros(100, dtype=np.float32), "ru", "IT terms")
    assert segs[0]["no_speech_prob"] == 0.01 and "avg_logprob" in segs[0]
    assert calls["transcribe"] == {"language": "ru", "initial_prompt": "IT terms",
                                   "condition_on_previous_text": False, "verbose": None, "fp16": True}
    assert be.model.dtype == torch.float16  # fp16 on GPU
    be.free()
    assert be.model is None


def test_unpinned_checkpoint_refused(fake_whisper):
    w, _ = fake_whisper
    w._MODELS["turbo"] = "https://example.invalid/models/deadbeef/large-v3-turbo.pt"
    with pytest.raises(RuntimeError, match="not the pinned one"):
        ow.TorchWhisper("turbo", device="cpu").lang_probs(np.zeros(10, dtype=np.float32), ["uk"])
