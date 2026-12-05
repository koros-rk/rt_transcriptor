"""MLX ASR backends (Apple Silicon) and the hybrid Whisper+Parakeet router."""

from __future__ import annotations

import gc
import json
import subprocess
import tempfile
from pathlib import Path

from ...config import SR
from ...util import log, pinned, worker_cmd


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


class Hybrid:
    """Whisper (mlx) does language-ID; chunks in `alt_langs` go to another backend (default
    Parakeet UK, best on Ukrainian/English) in a child process (torch and mlx must not share a
    process on macOS); the rest (Russian) stays on Whisper."""
    has_lid = True

    def __init__(self, whisper_repo: str, alt: str, alt_langs=("uk", "en")):
        self.w = MlxWhisper(whisper_repo)
        self.alt, self.alt_langs, self.cache = alt, set(alt_langs), {}

    def lang_probs(self, audio, allowed):
        return self.w.lang_probs(audio, allowed)

    def prefetch(self, items: list[dict]) -> None:
        import numpy as np
        todo = [it for it in items if it["lng"] in self.alt_langs]
        if not todo:
            return
        # free Whisper (~1.6 GB) while the torch child holds Parakeet (~2.5 GB); it is
        # reloaded lazily from the local cache for the Russian turns afterwards
        free_whisper()
        with tempfile.TemporaryDirectory() as td:
            npz, out = Path(td) / "in.npz", Path(td) / "out.json"
            np.savez(npz, *[it["chunk"] for it in todo])
            log(f"  {self.alt}: {len(todo)} of {len(items)} turns ({'/'.join(sorted(self.alt_langs))})")
            r = subprocess.run(worker_cmd("asr", self.alt, str(npz), str(out)))
            texts = json.loads(out.read_text()) if r.returncode == 0 and out.exists() else None
        if texts is None or len(texts) != len(todo):
            # degrade instead of losing the whole job after diarization + language-ID
            log(f"  {self.alt} worker failed (exit {r.returncode}); these turns fall back to Whisper")
            return
        for it, t in zip(todo, texts):
            self.cache[id(it["chunk"])] = t

    def transcribe(self, audio, lang, prompt):
        if id(audio) in self.cache:
            return [{"text": self.cache[id(audio)]}]
        return self.w.transcribe(audio, lang, prompt)
