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

from abc import ABC, abstractmethod
from typing import Iterator, Protocol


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
    diar_device: str = "cpu"           # pyannote device
    diar_fallback: str | None = None   # retry device when diar_device fails
    default_asr: str = "hybrid"
    default_llm: str = "qwen3.5-9b"
    llm_aliases: dict[str, str] = {}

    @abstractmethod
    def asr_backends(self) -> list[str]:
        """Names accepted by make_backend (for --model help / API validation)."""

    @abstractmethod
    def make_backend(self, name: str, beams: int = 1) -> AsrBackend: ...

    def free_asr_memory(self) -> None:
        """Release ASR model memory before the next heavy stage (default: nothing)."""

    @abstractmethod
    def load_llm(self, name: str) -> LocalLLM: ...

    def describe(self) -> dict:
        return {"platform": self.name, "implemented": self.implemented, "diar_device": self.diar_device,
                "default_asr": self.default_asr, "asr_backends": self.asr_backends(),
                "default_llm": self.default_llm, "llms": sorted(self.llm_aliases)}


class NotSupported(RuntimeError):
    pass
