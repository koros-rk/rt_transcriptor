"""The real Worker with a stub pipeline: cancel must end the pipeline AND what it started."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from rt_server import config, jobs

STUB = r'''
import subprocess, sys, time, pathlib
out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1]); out.mkdir(parents=True, exist_ok=True)
c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
(out / "grandchild.pid").write_text(str(c.pid))
time.sleep(120)
'''


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX run of the same code path")
def test_cancel_kills_pipeline_tree(tmp_path, monkeypatch):
    stub = tmp_path / "stub.py"
    stub.write_text(STUB)
    exe = tmp_path / "rt-transcribe"
    exe.write_text(f"#!{sys.executable}\nimport runpy, sys; runpy.run_path({str(stub)!r}, run_name='__main__')\n")
    exe.chmod(0o755)
    monkeypatch.setattr(config.settings, "transcribe_cmd", str(exe))
    store = jobs.JobStore(tmp_path / "jobs.sqlite")
    w = jobs.Worker(store)
    w.start()
    monkeypatch.setattr(config.settings, "data_dir", tmp_path / "data")
    job = store.create(tmp_path / "in.wav", "in.wav", {})
    jid = job["id"]
    w.wake.set()
    pidf = Path(job["out_dir"]) / "grandchild.pid"
    for _ in range(200):
        if pidf.exists() and pidf.read_text():
            break
        time.sleep(0.05)
    gc = int(pidf.read_text())
    assert w.cancel(jid) is True
    assert w.wait_released(jid)
    time.sleep(0.5)
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(gc)], capture_output=True, text=True).stdout.strip()
    assert not st or st.startswith("Z"), f"grandchild {gc} still running ({st})"
    assert store.get(jid)["status"] == "cancelled"
    w.shutdown()
