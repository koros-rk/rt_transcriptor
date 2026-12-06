"""Linux platform: AMD (ROCm) and NVIDIA (CUDA) GPUs through PyTorch, CPU as a slow fallback.

  * diarization: pyannote community-1 on the torch device (ROCm builds use the "cuda" device name);
  * ASR: hybrid router in one process: openai-whisper large-v3-turbo (language-ID + Russian) and
    Parakeet TDT UK via transformers (Ukrainian / English), see backends/hybrid.py;
  * local LLM ("model" mode): llama.cpp `llama-server` with the Qwen3.5 9B GGUF (llm/llamacpp.py).

The profile (rocm | cuda | cpu) comes from the installed torch build, override with
RT_GPU_PROFILE. Validated on AMD (RX 7800 XT, 2026-12-06): headless (plan P2b) and model mode with
llama.cpp Vulkan (P3). NVIDIA is P5.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path

from ..config import GGUF_MODELS, LLAMA_CPP_BUILD, WHISPER_CHECKPOINTS
from .base import NotSupported, Platform

_MSG = ("{name}: {what} not validated yet (see rt_pipeline/platforms/linux.py). "
        "Set RT_EXPERIMENTAL_PLATFORM=1 to run it anyway.")

PARAKEET_UK = "ihnatov-yuri/parakeet-tdt-0.6b-v3-uk"

# name: (kind, model)
ASR = {
    "turbo": ("openai-whisper", "turbo"),
    "parakeet-uk": ("hf-tdt", PARAKEET_UK),
    "whisper-uk": ("hf-whisper", "ihnatov-yuri/whisper-large-v3-turbo-uk"),
    "hf-large": ("hf-whisper", "openai/whisper-large-v3"),
}

LLMS = {
    "qwen3.5-9b": "unsloth/Qwen3.5-9B-GGUF",   # Q4_K_M, ~5.7 GB VRAM
}


@functools.lru_cache(maxsize=1)
def _torch_profile() -> tuple[str, str, str]:
    """(profile, vendor, device) from the installed torch build and the visible GPU."""
    forced = os.environ.get("RT_GPU_PROFILE")
    table = {"rocm": ("rocm", "amd", "cuda"), "cuda": ("cuda", "nvidia", "cuda"), "cpu": ("cpu", "cpu", "cpu")}
    if forced:
        if forced not in table:
            raise NotSupported(f"RT_GPU_PROFILE={forced!r}: use rocm | cuda | cpu")
        return table[forced]
    try:
        import torch
    except ImportError:
        return table["cpu"]
    if not torch.cuda.is_available():
        if Path("/dev/kfd").exists() or Path("/proc/driver/nvidia/version").exists():
            # e.g. a plain `uv sync` / `uv run` (no --extra) swaps in the generic torch build
            from ..util import log
            log(f"WARNING: a GPU is present but torch {torch.__version__} cannot use it; reinstall with "
                "`uv sync --locked --extra rocm` (AMD) or `--extra cuda` (NVIDIA). Running on CPU.")
        return table["cpu"]
    return table["rocm"] if getattr(torch.version, "hip", None) else table["cuda"]


def _driver() -> str | None:
    """amdgpu module version (in-tree driver: the kernel release) or the NVIDIA driver version."""
    p = Path("/sys/module/amdgpu/version")
    if p.is_file():
        return "amdgpu " + p.read_text(encoding="utf-8").strip()
    if Path("/sys/module/amdgpu").is_dir():
        return "amdgpu (in-tree) kernel " + os.uname().release
    p = Path("/proc/driver/nvidia/version")
    if p.is_file():
        return p.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    return None


class LinuxPlatform(Platform):
    name = "linux"
    implemented = True
    diar_fallback = "cpu"
    default_asr = "hybrid"
    default_llm = "qwen3.5-9b"
    llm_aliases = LLMS

    @property
    def profile(self) -> str:
        return _torch_profile()[0]

    @property
    def vendor(self) -> str:  # type: ignore[override]
        return _torch_profile()[1]

    @property
    def torch_device(self) -> str:  # type: ignore[override]
        return _torch_profile()[2]

    def _check(self, what: str = "the platform"):
        if not self.implemented and os.environ.get("RT_EXPERIMENTAL_PLATFORM") != "1":
            raise NotSupported(_MSG.format(name=self.name, what=what))

    def asr_backends(self) -> list[str]:
        return ["hybrid", *ASR]

    def _make(self, name: str, beams: int = 1):
        dev = self.torch_device
        kind, model = ASR.get(name, ("hf-whisper", name))
        if kind == "openai-whisper":
            from ..backends.openai_whisper_backend import TorchWhisper
            return TorchWhisper(model, device=dev)
        from ..backends.torch_backends import HfTdt, HfWhisper
        if kind == "hf-tdt":
            return HfTdt(model, device=dev)
        return HfWhisper(model, beams, device=dev)

    def make_backend(self, name: str, beams: int = 1):
        self._check()
        if name.startswith("hybrid"):  # hybrid[:whisper[:alt]]
            from ..backends.hybrid import Hybrid
            from ..backends.openai_whisper_backend import empty_cache
            parts = name.split(":")
            w = parts[1] if len(parts) > 1 else "turbo"
            alt = parts[2] if len(parts) > 2 else "parakeet-uk"
            return Hybrid(self._make(w, beams), alt, isolate=False,
                          make_alt=lambda: self._make(alt), after_alt=empty_cache)
        return self._make(name, beams)

    def free_asr_memory(self) -> None:
        from ..backends.openai_whisper_backend import empty_cache
        empty_cache()

    def gpu_info(self) -> dict:
        info = {"profile": self.profile, **super().gpu_info(), "driver": _driver()}
        from importlib.metadata import PackageNotFoundError, version
        try:
            info["rocm_sdk"] = version("rocm-sdk-core")
        except PackageNotFoundError:
            pass
        return info

    def extra_pins(self) -> dict:
        return {f"openai-whisper:{k}": v for k, v in WHISPER_CHECKPOINTS.items()} | \
               {f"{r}/{f}": rev for r, (rev, f) in GGUF_MODELS.items()} | {"llama.cpp": LLAMA_CPP_BUILD}

    def load_llm(self, name: str):
        self._check()
        from ..llm.llamacpp import LlamaCppLLM
        repo = LLMS.get(name, name)
        if repo not in GGUF_MODELS:
            raise NotSupported(f"{self.name}: no pinned GGUF for {name!r} ({', '.join(LLMS)})")
        return LlamaCppLLM(repo)
