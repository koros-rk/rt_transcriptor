"""Platform detection. Override with RT_PLATFORM=mac|linux|windows."""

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
        elif sys.platform == "win32":
            name = "windows"
        else:
            name = sys.platform
    if name == "mac":
        from .mac import MacPlatform
        return MacPlatform()
    if name == "linux":
        from .linux import LinuxPlatform
        return LinuxPlatform()
    if name == "windows":
        from .windows import WindowsPlatform
        return WindowsPlatform()
    raise NotSupported(f"platform '{name}' is not supported (supported: Apple Silicon macOS, Linux, Windows; "
                       "RT_PLATFORM=mac|linux|windows)")


__all__ = ["get_platform", "Platform", "NotSupported"]
