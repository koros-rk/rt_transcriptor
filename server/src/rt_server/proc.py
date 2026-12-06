"""Process tree of one pipeline job: start, terminate, kill — POSIX and Windows.

POSIX: the pipeline runs in its own session; terminate = SIGTERM to the process group (the
pipeline cleans up and exits), kill = SIGKILL to the group (ffmpeg, workers, llama-server).

Windows: there are no process groups or signals for a windowless child, so the pipeline is put
into a Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE. Everything it starts afterwards
(workers, ffmpeg, local edit, llama-server) is in the same job; terminate and kill both end the
whole job at once, and if the server itself dies (task stopped, crash), Windows closes the job
handle and kills the job too: no orphaned GPU processes. If a Job Object cannot be set up, kill
falls back to `taskkill /T /F` (the tree by parent pid).
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import signal
import subprocess
import sys

WINDOWS = sys.platform == "win32"


def popen_kwargs() -> dict:
    """Popen arguments that give the pipeline its own process group (and no console window)."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def no_window() -> dict:
    """Popen/run arguments for helper commands: no console window flashing up when the server
    itself runs windowless (pythonw under the scheduled task)."""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}


# ---------------------------------------------------------------- Windows Job Object (ctypes)
# Field types are fixed-size so the layout is the same as the Windows x64 headers on any build
# host (tests check the sizes: 64 and 144 bytes).
_DWORD, _HANDLE, _BOOL = ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int


class _BasicLimit(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", _DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", _DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", _DWORD), ("SchedulingClass", _DWORD)]


class _IoCounters(ctypes.Structure):  # IO_COUNTERS
    _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                               "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _ExtendedLimit(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


_JobObjectExtendedLimitInformation = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_TERMINATE, _PROCESS_SET_QUOTA = 0x0001, 0x0100


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k.CreateJobObjectW.argtypes, k.CreateJobObjectW.restype = (ctypes.c_void_p, ctypes.c_wchar_p), _HANDLE
    k.SetInformationJobObject.argtypes = (_HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD)
    k.SetInformationJobObject.restype = _BOOL
    k.OpenProcess.argtypes, k.OpenProcess.restype = (_DWORD, _BOOL, _DWORD), _HANDLE
    k.AssignProcessToJobObject.argtypes, k.AssignProcessToJobObject.restype = (_HANDLE, _HANDLE), _BOOL
    k.TerminateJobObject.argtypes, k.TerminateJobObject.restype = (_HANDLE, ctypes.c_uint), _BOOL
    k.CloseHandle.argtypes, k.CloseHandle.restype = (_HANDLE,), _BOOL
    return k


class _WinJob:
    def __init__(self, k32, handle):
        self.k32, self.h = k32, handle

    @classmethod
    def attach(cls, pid: int) -> "_WinJob | None":
        """New kill-on-close job with process `pid` in it; None (logged) if that fails."""
        job = None
        try:
            k32 = _kernel32()
            job = k32.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(job, _JobObjectExtendedLimitInformation,
                                               ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            hp = k32.OpenProcess(_PROCESS_TERMINATE | _PROCESS_SET_QUOTA, False, pid)
            if not hp:
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            try:
                if not k32.AssignProcessToJobObject(job, hp):
                    raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            finally:
                k32.CloseHandle(hp)
            return cls(k32, job)
        except Exception as e:  # noqa: BLE001
            print(f"rt-server: no Job Object for pid {pid} ({e}); kill falls back to taskkill /T",
                  file=sys.stderr, flush=True)
            if job:
                with contextlib.suppress(Exception):
                    k32.CloseHandle(job)
            return None

    def terminate(self) -> None:
        if self.h:
            self.k32.TerminateJobObject(self.h, 1)

    def close(self) -> None:
        if self.h:
            self.k32.CloseHandle(self.h)  # kill-on-close: ends anything still in the job
            self.h = None


def _taskkill(pid: int) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30,
                       creationflags=subprocess.CREATE_NO_WINDOW)


def _killpg(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)  # type: ignore[attr-defined]


# ---------------------------------------------------------------- public API
class ProcTree:
    """The started pipeline and everything it spawns."""

    def __init__(self, p: subprocess.Popen):
        self.p = p
        self.pid = p.pid
        self._job = _WinJob.attach(p.pid) if WINDOWS else None

    def terminate(self) -> None:
        """Ask the tree to stop (POSIX: SIGTERM, the pipeline cleans up). Windows: same as kill()."""
        if WINDOWS:
            self.kill()
        else:
            _killpg(self.pid, signal.SIGTERM)

    def kill(self) -> None:
        if not WINDOWS:
            _killpg(self.pid, signal.SIGKILL)  # type: ignore[attr-defined]
        elif self._job:
            self._job.terminate()
        elif self.p.poll() is None:
            _taskkill(self.pid)

    def close(self) -> None:
        """After the pipeline exited: end leftovers and release the job handle."""
        self.kill()
        if self._job:
            self._job.close()


def command_line(pid: int) -> str:
    """Command line of a running process ('' if unknown or gone)."""
    try:
        if WINDOWS:
            ps = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                  f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"]
            return subprocess.run(ps, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=20, creationflags=subprocess.CREATE_NO_WINDOW).stdout
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def kill_stale(pid: int) -> None:
    """Kill a pipeline left over from a previous server run (its tree / process group)."""
    if WINDOWS:
        _taskkill(pid)
    else:
        _killpg(pid, signal.SIGKILL)  # type: ignore[attr-defined]
