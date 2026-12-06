"""Per-user folders (no settings import: background.py needs them before the settings load)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"


def config_dir() -> Path:
    """Settings folder; its `env` file holds RT_* settings and secrets (KEY=VALUE lines).
    Windows: %APPDATA%\\rt-transcriptor; elsewhere $XDG_CONFIG_HOME/rt-transcriptor
    (default ~/.config/rt-transcriptor). Same rule as rt_pipeline.util.config_dir()."""
    if WINDOWS:
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "rt-transcriptor"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "rt-transcriptor"


def default_data_dir() -> Path:
    """Jobs database and job folders. Windows: %LOCALAPPDATA%\\rt-transcriptor."""
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "rt-transcriptor"
    return Path.home() / ".local" / "share" / "rt-transcriptor"


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines (systemd EnvironmentFile subset): '#' comments, optional `export `,
    optional matching quotes around the value. Missing file -> {}."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()  # -sig: Notepad may add a BOM
    except OSError:
        return {}
    out = {}
    for ln in lines:
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        k, sep, v = ln.removeprefix("export ").partition("=")
        k, v = k.strip(), v.strip()
        if not sep or not k or not (k[0].isalpha() or k[0] == "_") or not all(c.isalnum() or c == "_" for c in k):
            continue
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        out[k] = v
    return out
