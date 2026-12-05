"""Windows platform — STUB (planned: NVIDIA CUDA, same plan as Linux).

Differences to keep in mind when implementing:
  * no `zsh` for the HF token (use HF_TRANSCRIPTION_TOKEN / HF_TOKEN env or `hf auth login`);
  * ffmpeg must be on PATH (winget install ffmpeg);
  * vLLM is Linux-only: use llama.cpp (llama-cpp-python, CUDA build) for the local LLM;
  * paths with spaces / non-ASCII names: always pass argv lists (already the case).
"""

from __future__ import annotations

from .linux import LinuxPlatform


class WindowsPlatform(LinuxPlatform):
    name = "windows"
