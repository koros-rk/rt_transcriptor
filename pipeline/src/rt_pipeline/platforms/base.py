"""Platform profile interface.

A platform decides which concrete backends run the hardware-specific parts of the
pipeline. Everything else (ffmpeg, turn logic, language choice, filters, outputs, edits,
the local-edit guard) is shared code.

Hardware-specific parts:
  * diarization device for pyannote (torch): mps / cuda / cpu
  * ASR backends: objects with
        has_lid: bool
        lang_probs(audio, allowed) -> {lang: prob}      (only if has_lid)
        transcribe(audio, lang, prompt) -> [{"text", "no_speech_prob"?, "avg_logprob"?}]
        prefetch(items) -> None                          (optional batch pre-pass)
  * memory release between stages
  * local LLM runtime for the "model" finishing mode
"""

from __future__ import annotations

import functools
import shutil
import subprocess
from abc import ABC, abstractmethod
from typing import Iterator, Protocol

# packages whose versions decide the numbers; reported by describe() and in result.json
_PACKAGES = ("torch", "torchaudio", "transformers", "pyannote.audio", "openai-whisper",
             "huggingface-hub", "numpy", "mlx", "mlx-whisper", "mlx-lm", "parakeet-mlx")


class AsrBackend(Protocol):
    has_lid: bool

    def transcribe(self, audio, lang: str | None, prompt: str | None) -> list[dict]: ...


class LocalLLM(Protocol):
    repo: str

    def chat_prompt(self, user_text: str) -> str:
        """Model-specific chat template with reasoning/thinking switched off."""

    def stream(self, prompt: str, max_tokens: int) -> Iterator[str]:
        """Greedy (temperature 0) generation, yielding text pieces."""

    def peak_memory_gb(self) -> float: ...


class Platform(ABC):
    name: str = "base"
    implemented: bool = False
    vendor: str = "cpu"                # apple | amd | nvidia | cpu
    torch_device: str = "cpu"          # device for in-process torch models (mps | cuda | cpu)
    diar_fallback: str | None = None   # retry device when diar_device fails
    default_asr: str = "hybrid"
    default_llm: str = "qwen3.5-9b"
    llm_aliases: dict[str, str] = {}

    @property
    def diar_device(self) -> str:
        """pyannote device; a subclass may pin it with a class attribute."""
        return self.torch_device

    @abstractmethod
    def asr_backends(self) -> list[str]:
        """Names accepted by make_backend (for --model help / API validation)."""

    @abstractmethod
    def make_backend(self, name: str, beams: int = 1) -> AsrBackend: ...

    def free_asr_memory(self) -> None:
        """Release ASR model memory before the next heavy stage (default: nothing)."""

    @abstractmethod
    def load_llm(self, name: str) -> LocalLLM: ...

    def gpu_info(self) -> dict:
        """GPU name, architecture, memory, runtime and driver versions (never raises)."""
        try:
            import torch
            info: dict = {"torch_hip": getattr(torch.version, "hip", None), "torch_cuda": torch.version.cuda}
            if torch.cuda.is_available():
                pr = torch.cuda.get_device_properties(0)
                info.update(name=pr.name, vram_gb=round(pr.total_memory / 2**30, 1),
                            arch=getattr(pr, "gcnArchName", None) or f"sm_{pr.major}{pr.minor}")
            return info
        except Exception as e:  # noqa: BLE001  (diagnostics only)
            return {"error": f"{type(e).__name__}: {e}"[:200]}

    def extra_pins(self) -> dict:
        """Pins outside MODEL_REVISIONS (checkpoint digests, llama.cpp build) for describe()."""
        return {}

    def describe(self, full: bool = False) -> dict:
        d = {"platform": self.name, "implemented": self.implemented, "vendor": self.vendor,
             "torch_device": self.torch_device, "diar_device": self.diar_device,
             "default_asr": self.default_asr, "asr_backends": self.asr_backends(),
             "default_llm": self.default_llm, "llms": sorted(self.llm_aliases)}
        if full:
            from ..config import MODEL_REVISIONS
            d.update(gpu=self.gpu_info(), packages=package_versions(), ffmpeg=ffmpeg_version(),
                     models={**MODEL_REVISIONS, **self.extra_pins()})
        return d


def package_versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version
    out = {}
    for p in _PACKAGES:
        try:
            out[p] = version(p)
        except PackageNotFoundError:
            pass
    return out


@functools.lru_cache(maxsize=1)
def ffmpeg_version() -> str | None:
    exe = shutil.which("ffmpeg")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-hide_banner", "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        return out.stdout.split("\n", 1)[0].removeprefix("ffmpeg version ").split(" ", 1)[0] or None
    except Exception:  # noqa: BLE001
        return None


class NotSupported(RuntimeError):
    pass
