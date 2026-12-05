"""macOS / Apple Silicon platform: MLX (Whisper, Parakeet, local LLMs) + torch on MPS."""

from __future__ import annotations

from ...backends.torch_backends import HfTdt, HfWhisper
from ..base import Platform
from .mlx_backends import Hybrid, MlxParakeet, MlxWhisper, free_whisper

WHISPER_TURBO = "mlx-community/whisper-large-v3-turbo"

# name: (factory kind, repo)
ASR = {
    "turbo": ("mlx-whisper", WHISPER_TURBO),
    "large": ("mlx-whisper", "mlx-community/whisper-large-v3-mlx"),
    "hf-large": ("hf-whisper", "openai/whisper-large-v3"),
    "whisper-uk": ("hf-whisper", "ihnatov-yuri/whisper-large-v3-turbo-uk"),
    "parakeet": ("mlx-parakeet", "mlx-community/parakeet-tdt-0.6b-v3"),
    "parakeet-uk": ("hf-tdt", "ihnatov-yuri/parakeet-tdt-0.6b-v3-uk"),
}

LLMS = {
    "qwen3.5-9b": "mlx-community/Qwen3.5-9B-MLX-4bit",   # default, ~6 GB, best measured
    "qwen3.5-4b": "mlx-community/Qwen3.5-4B-MLX-4bit",   # ~3 GB, faster, ~no effect
    "gemma3-12b": "mlx-community/gemma-3-12b-it-qat-4bit",
    "qwen3-14b": "Qwen/Qwen3-14B-MLX-4bit",
}


class MlxLLM:
    def __init__(self, repo: str):
        from mlx_lm import load
        from mlx_lm.sample_utils import make_sampler

        from ...util import pinned
        self.repo = repo
        self.model, self.tok = load(pinned(repo))
        self.sampler = make_sampler(temp=0.0)

    def chat_prompt(self, user_text: str) -> str:
        kw = {"enable_thinking": False} if "qwen" in self.repo.lower() else {}
        return self.tok.apply_chat_template([{"role": "user", "content": user_text}],
                                            add_generation_prompt=True, **kw)

    def stream(self, prompt, max_tokens: int):
        from mlx_lm import stream_generate
        for r in stream_generate(self.model, self.tok, prompt, max_tokens=max_tokens, sampler=self.sampler):
            yield r.text

    def peak_memory_gb(self) -> float:
        import mlx.core as mx
        return round(mx.get_peak_memory() / 2**30, 2)


class MacPlatform(Platform):
    name = "mac"
    implemented = True
    diar_device = "mps"
    diar_fallback = "cpu"
    default_asr = "hybrid"
    default_llm = "qwen3.5-9b"
    llm_aliases = LLMS

    def asr_backends(self) -> list[str]:
        return ["hybrid", *ASR]

    def make_backend(self, name: str, beams: int = 1):
        if name.startswith("hybrid"):  # hybrid[:whisper[:alt]]
            parts = name.split(":")
            w = parts[1] if len(parts) > 1 else "turbo"
            return Hybrid(ASR[w][1] if w in ASR else w, parts[2] if len(parts) > 2 else "parakeet-uk")
        kind, repo = ASR.get(name, ("mlx-whisper", name))
        if kind == "mlx-whisper":
            return MlxWhisper(repo)
        if kind == "mlx-parakeet":
            return MlxParakeet(repo)
        if kind == "hf-whisper":
            return HfWhisper(repo, beams)
        return HfTdt(repo)

    def free_asr_memory(self) -> None:
        free_whisper()

    def load_llm(self, name: str) -> MlxLLM:
        return MlxLLM(LLMS.get(name, name))
