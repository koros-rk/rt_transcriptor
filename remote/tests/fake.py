"""A folder instead of Modal. `python fake.py <cloud dir> <rt-transcribe-modal args>` runs the
command against it; the "container" is a separate process, so it outlives a detached client."""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from rt_remote.cloud import Temporary


class FakeCloud:
    def __init__(self, root: Path):
        self.root = root
        self.jobs = root / "jobs"
        self.jobs.mkdir(parents=True, exist_ok=True)

    def _flaky(self):
        f = self.root / "fail"  # number of calls that still fail
        if f.exists() and (n := int(f.read_text())) > 0:
            f.write_text(str(n - 1))
            raise Temporary("no route")

    def upload(self, key, files):
        self._flaky()
        for name, src in files.items():
            p = self.jobs / key / "in" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(src if isinstance(src, bytes) else src.read_bytes())

    def start(self, key):
        p = subprocess.Popen([sys.executable, __file__, "--container", str(self.root), key], start_new_session=True)
        (self.root / "starts").open("a").write(f"{p.pid} {key}\n")
        return f"{p.pid}"

    def poll(self, call_id):
        self._flaky()
        f = self.root / f"result-{call_id}"
        return json.loads(f.read_text()) if f.exists() else None

    def read(self, key, path):
        f = self.jobs / key / path
        return f.read_bytes() if f.exists() else None

    def cancel(self, call_id):
        (self.root / "cancelled").open("a").write(call_id + "\n")
        try:
            os.killpg(int(call_id), signal.SIGKILL)
        except ProcessLookupError:
            pass

    def remove(self, key):
        import shutil
        shutil.rmtree(self.jobs / key, ignore_errors=True)


if __name__ == "__main__":
    if sys.argv[1] == "--container":
        from rt_remote.runner import run_job
        root, key = Path(sys.argv[2]), sys.argv[3]
        res = run_job(root / "jobs" / key, os.environ["FAKE_PIPELINE"], dict(os.environ), root / "work", lambda: None, 0.3)
        tmp = root / f"tmp-{os.getpid()}"
        tmp.write_text(json.dumps({**res, "gpu": "fake"}))
        tmp.rename(root / f"result-{os.getpid()}")
    else:
        from rt_remote import cli
        cli.POLL = 0.3
        rc = cli.main(sys.argv[2:], FakeCloud(Path(sys.argv[1])))
        sys.stdout.flush()
        os._exit(rc)
