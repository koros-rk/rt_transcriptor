"""Platform detection. Override with RT_PLATFORM=mac|linux.

Supported: Apple Silicon macOS (native) and Linux x86_64 (native or in the Docker image).
Windows is not supported (also not through Docker Desktop / WSL2)."""

from __future__ import annotations

import functools
import os
import platform as _pf
import sys

from .base import NotSupported, Platform


@functools.lru_cache(maxsize=1)
def get_platform() -> Platform:
    name = os.environ.get("RT_PLATFORM")
    if not name:
        if sys.platform == "darwin":
            name = "mac" if _pf.machine() == "arm64" else "mac-intel"
        elif sys.platform.startswith("linux"):
            name = "linux"
        else:
            name = sys.platform
    if name == "mac":
        from .mac import MacPlatform
        return MacPlatform()
    if name == "linux":
        from .linux import LinuxPlatform
        return LinuxPlatform()
    raise NotSupported(f"platform '{name}' is not supported (supported: Apple Silicon macOS and Linux x86_64, "
                       "natively or in the Docker image; Windows is not supported)")


__all__ = ["get_platform", "Platform", "NotSupported"]
