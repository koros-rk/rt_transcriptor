"""Linux platform — STUB (planned: NVIDIA CUDA).

Plan for an implementation (the shared pipeline code does not change):
  * diarization: pyannote community-1 on "cuda" (works as is, device only);
  * ASR: replace the MLX parts of the hybrid router:
      - language-ID + Russian turns: faster-whisper large-v3-turbo (CTranslate2, CUDA) or
        transformers Whisper (`backends.torch_backends.HfWhisper`, device="cuda");
      - Ukrainian/English turns: Parakeet UK via transformers (`HfTdt`, device="cuda") —
        no process isolation needed (no MLX/torch libomp clash on Linux);
  * local LLM ("model" mode): vLLM or llama.cpp server with Qwen3.5 9B (GGUF/AWQ) behind
    the `LocalLLM` interface (chat_prompt / stream / peak_memory_gb);
  * dependencies: add a `cuda` extra in pyproject (faster-whisper, vllm or llama-cpp-python),
    lock per platform with `uv lock`.
Validate on the eval set (same 21 samples) before enabling: numbers must match the mac
reference within noise.

Until then the platform refuses to run (set RT_EXPERIMENTAL_PLATFORM=1 to try the untested
torch-only route: HfWhisper for language-ID/ru + HfTdt for uk/en, no local LLM).
"""

from __future__ import annotations

import os

from .base import NotSupported, Platform

_MSG = ("{name}: not implemented yet (planned: CUDA backends, see "
        "rt_pipeline/platforms/linux.py). Set RT_EXPERIMENTAL_PLATFORM=1 for the untested torch-only route.")


class TorchHybrid:
    """Untested torch-only router (same logic as mac Hybrid, single process)."""
    has_lid = True

    def __init__(self, device: str):
        from ..backends.torch_backends import HfTdt, HfWhisper
        self.w = HfWhisper("openai/whisper-large-v3-turbo", device=device)
        self.alt = HfTdt("ihnatov-yuri/parakeet-tdt-0.6b-v3-uk", device=device)

    def lang_probs(self, audio, allowed):
        return self.w.lang_probs(audio, allowed)

    def transcribe(self, audio, lang, prompt):
        return (self.alt if lang in ("uk", "en") else self.w).transcribe(audio, lang, prompt)


class LinuxPlatform(Platform):
    name = "linux"
    implemented = False
    diar_device = "cuda"
    diar_fallback = "cpu"
    default_asr = "hybrid"
    default_llm = "qwen3.5-9b"
    llm_aliases: dict[str, str] = {}

    def _check(self):
        if os.environ.get("RT_EXPERIMENTAL_PLATFORM") != "1":
            raise NotSupported(_MSG.format(name=self.name))

    def asr_backends(self) -> list[str]:
        return ["hybrid"]

    def make_backend(self, name: str, beams: int = 1):
        self._check()
        if name != "hybrid":
            raise NotSupported(f"{self.name}: only 'hybrid' is wired (experimental)")
        import torch
        return TorchHybrid("cuda" if torch.cuda.is_available() else "cpu")

    def load_llm(self, name: str):
        raise NotSupported(_MSG.format(name=self.name) + " (local LLM: planned vLLM / llama.cpp)")
