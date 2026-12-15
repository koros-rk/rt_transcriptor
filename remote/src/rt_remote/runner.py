"""What the Modal function does for one job. No Modal import here: tests run it as is, and
deploy/modal/app.py ships this one file into the image.

Job folder on the volume:
    in/job.json    {"protocol": 1, "file": "input.webm", "args": [...]}
    in/<file>      the audio
    in/terms.txt   domain terms of the job (optional)
    attempt        how many containers have started this job
    status.json, pipeline.log      copied here while the pipeline runs
    out/*          the results (no audio)
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

PROTOCOL = 1
TERMS = "terms.txt"
MAX_ATTEMPTS = 3  # Modal restarts crashed and preempted containers without a limit of its own
TOO_MANY_ATTEMPTS = 97


def run_job(job: Path, command: str, env: dict, work: Path, commit: Callable[[], None], every: float = 4.0) -> dict:
    """Run the pipeline on a job folder; returns a small summary (never any text of the talk)."""
    t0 = time.time()
    spec = json.loads((job / "in" / "job.json").read_text(encoding="utf-8"))
    if spec.get("protocol") != PROTOCOL:
        return {"protocol": PROTOCOL, "rc": 2, "seconds": 0.0, "files": []}
    counter = job / "attempt"
    attempt = 1 + (int(counter.read_text()) if counter.exists() else 0)
    counter.write_text(str(attempt))
    commit()
    if attempt > MAX_ATTEMPTS:
        return {"protocol": PROTOCOL, "rc": TOO_MANY_ATTEMPTS, "seconds": 0.0, "files": []}

    # the pipeline works on the container's own disk: its temporary wav files must not reach the volume
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(job / "out", ignore_errors=True)
    out, log = work / "out", work / "pipeline.log"
    out.mkdir(parents=True)

    def publish() -> None:
        for src, name in ((out / "pipeline_status.json", "status.json"), (log, "pipeline.log")):
            if src.exists():
                shutil.copyfile(src, job / name)
        commit()

    terms = job / "in" / TERMS
    extra = ["--terms", str(terms)] if terms.exists() else []
    with open(log, "wb") as logf:
        p = subprocess.Popen([command, str(job / "in" / spec["file"]), "-o", str(out), *spec["args"], *extra, "--no-mp3"],
                             stdout=logf, stderr=subprocess.STDOUT, env=env)
        while True:
            try:
                rc = p.wait(timeout=every)
                break
            except subprocess.TimeoutExpired:
                publish()
    files = []
    if rc == 0:
        (job / "out").mkdir()
        for f in sorted(out.iterdir()):
            if f.is_file() and f.suffix not in (".wav", ".mp3"):
                shutil.copyfile(f, job / "out" / f.name)
                files.append(f.name)
    publish()
    shutil.rmtree(work, ignore_errors=True)
    return {"protocol": PROTOCOL, "rc": rc, "seconds": round(time.time() - t0, 1), "files": files}
