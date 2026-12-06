import ctypes
import os
import signal
import subprocess
import sys
import time

import pytest

from rt_server import proc


def test_job_object_struct_layout_matches_windows_x64():
    assert ctypes.sizeof(proc._BasicLimit) == 64
    assert ctypes.sizeof(proc._IoCounters) == 48
    assert ctypes.sizeof(proc._ExtendedLimit) == 144
    assert proc._ExtendedLimit.IoInfo.offset == 64 and proc._ExtendedLimit.ProcessMemoryLimit.offset == 112


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie child of this test process counts as gone
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("how", ["terminate", "kill"])
def test_posix_tree_is_killed(tmp_path, how):
    pidf = tmp_path / "child.pid"
    # parent ignores nothing; it starts a grandchild and waits (like rt-transcribe -> worker)
    p = subprocess.Popen([sys.executable, "-c", f"""
import subprocess, sys, time
c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
open({str(pidf)!r}, "w").write(str(c.pid))
time.sleep(60)
"""], **proc.popen_kwargs())
    for _ in range(100):
        if pidf.exists() and pidf.read_text():
            break
        time.sleep(0.05)
    child = int(pidf.read_text())
    t = proc.ProcTree(p)
    getattr(t, how)()
    p.wait(timeout=10)
    for _ in range(50):
        if not _alive(child):
            break
        time.sleep(0.1)
    assert not _alive(child), "grandchild survived"
    t.close()  # idempotent after the group is gone


class FakeJob:
    def __init__(self):
        self.calls = []

    def terminate(self):
        self.calls.append("terminate")

    def close(self):
        self.calls.append("close")


class FakePopen:
    pid = 4242

    def __init__(self, running=True):
        self.running = running

    def poll(self):
        return None if self.running else 0


def test_windows_tree_uses_job_object(monkeypatch):
    monkeypatch.setattr(proc, "WINDOWS", True)
    job = FakeJob()
    monkeypatch.setattr(proc._WinJob, "attach", classmethod(lambda cls, pid: job))
    monkeypatch.setattr(proc, "_taskkill", lambda pid: pytest.fail("taskkill must not be used with a job"))
    t = proc.ProcTree(FakePopen())
    t.terminate()          # Windows: no graceful channel -> kill the job
    t.close()
    assert job.calls == ["terminate", "terminate", "close"]


def test_windows_tree_falls_back_to_taskkill(monkeypatch):
    monkeypatch.setattr(proc, "WINDOWS", True)
    monkeypatch.setattr(proc._WinJob, "attach", classmethod(lambda cls, pid: None))
    killed = []
    monkeypatch.setattr(proc, "_taskkill", killed.append)
    t = proc.ProcTree(FakePopen(running=True))
    t.terminate()
    assert killed == [4242]
    t2 = proc.ProcTree(FakePopen(running=False))
    t2.kill()               # already exited: the pid may be reused, never taskkill it
    assert killed == [4242]


def test_windows_popen_kwargs(monkeypatch):
    monkeypatch.setattr(proc, "WINDOWS", True)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    assert proc.popen_kwargs() == {"creationflags": 0x200 | 0x08000000}
    assert proc.no_window() == {"creationflags": 0x08000000}
    monkeypatch.setattr(proc, "WINDOWS", False)
    assert proc.popen_kwargs() == {"start_new_session": True} and proc.no_window() == {}


def test_attach_failure_is_logged_not_raised(monkeypatch, capsys):
    monkeypatch.setattr(proc, "_kernel32", lambda: (_ for _ in ()).throw(OSError("no kernel32 here")))
    assert proc._WinJob.attach(1) is None
    assert "falls back to taskkill" in capsys.readouterr().err
