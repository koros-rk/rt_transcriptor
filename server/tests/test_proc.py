import os
import signal
import subprocess
import sys
import time

import pytest

from rt_server import proc


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie child of this test process counts as gone
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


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


def test_popen_kwargs_new_session():
    assert proc.popen_kwargs() == {"start_new_session": True}


def test_command_line_of_self_and_gone():
    assert "python" in proc.command_line(os.getpid()).lower()
    assert proc.command_line(2**22 + 12345) == ""
