"""MLX ASR backends (Apple Silicon) and the mac setup of the hybrid Whisper+Parakeet router."""

from __future__ import annotations

import gc
import tempfile

from ...backends.hybrid import Hybrid
from ...config import SR
from ...util import pinned


def _renorm(p: dict[str, float]) -> dict[str, float]:
    tot = sum(p.values()) or 1.0
    return {k: v / tot for k, v in p.items()}


def free_whisper() -> None:
    """mlx_whisper keeps the model in a class attribute (~1.6 GB); gc alone does not free it."""
    try:
        import mlx.core as mx
        from mlx_whisper.transcribe import ModelHolder
        ModelHolder.model = ModelHolder.model_path = None
        gc.collect()
        mx.clear_cache()
    except Exception:
        pass


class MlxWhisper:
    has_lid = True

    def __init__(self, repo: str):
        self.repo = repo

    def lang_probs(self, audio, allowed):
        import mlx.core as mx
        from mlx_whisper.audio import N_FRAMES, log_mel_spectrogram, pad_or_trim
        from mlx_whisper.transcribe import ModelHolder

        m = ModelHolder.get_model(pinned(self.repo), mx.float16)
        mel = log_mel_spectrogram(audio, n_mels=m.dims.n_mels)
        mel = pad_or_trim(mel, N_FRAMES, axis=-2).astype(mx.float16)
        _, probs = m.detect_language(mel)
        return _renorm({l: float(probs.get(l, 0.0)) for l in allowed})

    def transcribe(self, audio, lang, prompt):
        import mlx_whisper

        res = mlx_whisper.transcribe(audio, path_or_hf_repo=pinned(self.repo), language=lang,
                                     initial_prompt=prompt, condition_on_previous_text=False,
                                     verbose=None)
        return res["segments"]


class MlxParakeet:
    """parakeet-mlx (base multilingual Parakeet TDT v3)."""
    has_lid = False

    def __init__(self, repo: str):
        from parakeet_mlx import from_pretrained

        self.model = from_pretrained(repo)

    def transcribe(self, audio, lang, prompt):
        import mlx.core as mx

        res = self.model.transcribe_audio(mx.array(audio)) if hasattr(self.model, "transcribe_audio") else None
        if res is None:  # older API: needs a file
            import soundfile as sf
            with tempfile.NamedTemporaryFile(suffix=".wav") as f:
                sf.write(f.name, audio, SR)
                res = self.model.transcribe(f.name)
        return [{"text": res.text.strip()}]


def mac_hybrid(whisper_repo: str, alt: str, alt_langs=("uk", "en")) -> Hybrid:
    """MLX Whisper for language-ID / Russian; the alt backend (torch) in a child process."""
    return Hybrid(MlxWhisper(whisper_repo), alt, alt_langs, isolate=True, free_primary=free_whisper)
