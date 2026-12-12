"""Process tree of one pipeline job (macOS / Linux): start, terminate, kill.

The pipeline runs in its own session, so its process group holds everything it starts (workers,
ffmpeg, llama-server): terminate = SIGTERM to the group (the pipeline cleans up and exits),
kill = SIGKILL to the group.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess


def popen_kwargs() -> dict:
    """Popen arguments that give the pipeline its own session / process group."""
    return {"start_new_session": True}


def _killpg(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


class ProcTree:
    """The started pipeline and everything it spawns."""

    def __init__(self, p: subprocess.Popen):
        self.p = p
        self.pid = p.pid

    def terminate(self) -> None:
        """Ask the tree to stop (SIGTERM; the pipeline cleans up)."""
        _killpg(self.pid, signal.SIGTERM)

    def detach(self) -> None:
        """Server shutdown with a remote pipeline: the command leaves, its call goes on (SIGHUP)."""
        _killpg(self.pid, signal.SIGHUP)

    def kill(self) -> None:
        _killpg(self.pid, signal.SIGKILL)

    def close(self) -> None:
        """After the pipeline exited: end leftovers of its group."""
        self.kill()


def command_line(pid: int) -> str:
    """Command line of a running process ('' if unknown or gone)."""
    try:
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def kill_stale(pid: int) -> None:
    """Kill a pipeline left over from a previous server run (its process group)."""
    _killpg(pid, signal.SIGKILL)
