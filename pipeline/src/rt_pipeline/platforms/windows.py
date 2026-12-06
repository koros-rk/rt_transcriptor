"""Windows 10/11 platform: the Linux backends (platforms/linux.py) on Windows.

Not validated on hardware yet (plan P6): `implemented = False`, so it runs only with
RT_EXPERIMENTAL_PLATFORM=1 (the Windows installer puts it into the service settings).
  * NVIDIA: torch CUDA (`--extra cuda`); other GPUs: torch on CPU (no Windows torch-ROCm 2.15);
  * local LLM: llama.cpp llama-server (CUDA build on NVIDIA, Vulkan otherwise), as on Linux;
  * HF token: env, `hf auth login`, or the settings file %APPDATA%\\rt-transcriptor\\env (no zsh);
  * ffmpeg must be on PATH (winget install Gyan.FFmpeg).
"""

from __future__ import annotations

from .linux import LinuxPlatform


class WindowsPlatform(LinuxPlatform):
    name = "windows"
    implemented = False  # plan P6
