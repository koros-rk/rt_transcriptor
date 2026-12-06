"""Logging, timestamps, Hugging Face token and pinned snapshots."""

from __future__ import annotations

import functools
import os
import subprocess
import sys
import time
from pathlib import Path

from .config import MODEL_REVISIONS, TOKEN_VAR


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def ts(sec: float, srt: bool = False) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}" if srt else f"{h:02d}:{m:02d}:{s:02d}"


@functools.lru_cache(maxsize=None)
def pinned(repo: str) -> str:
    """Local snapshot path of a pinned repo (downloaded once at the pinned commit); unpinned
    repos / local paths are returned unchanged."""
    rev = MODEL_REVISIONS.get(repo)
    if not rev:
        return repo
    from huggingface_hub import snapshot_download
    return snapshot_download(repo, revision=rev)


@functools.lru_cache(maxsize=1)
def get_token() -> str | None:
    """HF token: env -> huggingface-cli login file -> interactive zsh (token in ~/.zshrc).

    Never logged. The zsh output is fenced by markers so that anything ~/.zshrc prints
    to stdout (banners, `echo`, instant-prompt) cannot end up inside the token.
    """
    tok = os.environ.get(TOKEN_VAR) or os.environ.get("HF_TOKEN")
    if tok:
        return tok
    hf_file = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "token"
    if hf_file.is_file():
        tok = hf_file.read_text().strip()
        if tok:
            return tok
    if sys.platform == "win32":
        return None
    try:
        out = subprocess.run(["zsh", "-ic", f'printf "\\n<<VT>>%s<<VT>>\\n" "${TOKEN_VAR}"'],
                             capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        parts = out.stdout.split("<<VT>>")
        tok = parts[1].strip() if len(parts) >= 3 else ""
        return tok or None
    except Exception:
        return None


def worker_cmd(*args: str) -> list[str]:
    """Command line of a pipeline child process (same interpreter / venv)."""
    return [sys.executable, "-m", "rt_pipeline.workers", *args]
