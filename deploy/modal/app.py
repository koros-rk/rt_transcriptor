"""The transcription pipeline as a Modal app: rt-server with RT_PIPELINE=modal sends each job here.

    uv run --project remote modal run --env rt deploy/modal/app.py      # models to the volume, once
    uv run --project remote modal deploy --env rt deploy/modal/app.py   # deploy / update

Sent by `modal run`/`deploy`: the committed pipeline source and the pyannote model from the local
Hugging Face cache (it is gated; this way no token goes to the cloud). Guide: README.md.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import modal

APP = "rt-transcriptor"
DIAR_REPO = "models--pyannote--speaker-diarization-community-1"
BIN = "/opt/rt/pipeline/.venv/bin"


def tracked(*paths: str) -> Path:
    """The committed files in a temporary folder: nothing local can slip into the image."""
    repo = Path(__file__).resolve().parents[2]
    out = tempfile.mkdtemp(prefix="rt-modal-")
    tar = subprocess.run(["git", "-C", str(repo), "archive", "HEAD", *paths], check=True, capture_output=True).stdout
    subprocess.run(["tar", "-xf", "-", "-C", out], input=tar, check=True)
    return Path(out)


app = modal.App(APP)
jobs = modal.Volume.from_name("rt-jobs", create_if_missing=True)
models = modal.Volume.from_name("rt-models", create_if_missing=True)
image = modal.Image.from_registry("ubuntu:24.04", add_python="3.13")
small = modal.Image.debian_slim(python_version="3.13")
if modal.is_local():  # the module is imported again inside the container, where the image exists
    src = tracked("pipeline/pyproject.toml", "pipeline/uv.lock", "pipeline/.python-version", "pipeline/src",
                  "remote/src/rt_remote/runner.py")
    image = (
        image.apt_install("ca-certificates", "ffmpeg", "libgomp1")
        .pip_install("uv==0.11.28")
        .add_local_dir(src / "pipeline", "/opt/rt/pipeline", copy=True)
        # Modal's builders point uv at their own PyPI mirror; with another index URL than the one in
        # uv.lock, --locked refuses the lock as outdated
        .run_commands("cd /opt/rt/pipeline && env -u UV_INDEX_URL -u UV_INDEX -u UV_EXTRA_INDEX_URL UV_LINK_MODE=copy "
                      "uv sync --default-index https://pypi.org/simple --locked --no-dev --extra cuda "
                      "--managed-python -p 3.13")
        .env({"HF_HOME": "/models/hf", "HF_HUB_DISABLE_PROGRESS_BARS": "1", "PYTHONUNBUFFERED": "1"})
        .add_local_file(src / "remote/src/rt_remote/runner.py", "/opt/rt/runner.py", copy=True)
    )


@app.function(image=image, volumes={"/models": models}, timeout=1800, cpu=2, memory=4096, max_containers=1)
def prefetch() -> str:
    """The public models (about 4 GB); the gated one is uploaded by main()."""
    r = subprocess.run([f"{BIN}/rt-prefetch"], env={**os.environ, "RT_CACHE_DIR": "/models/rt-cache",
                                                    "RT_PLATFORM": "linux"}, capture_output=True, text=True)
    models.commit()
    if r.returncode:
        raise RuntimeError("rt-prefetch failed:\n" + (r.stdout + r.stderr)[-3000:])
    return r.stdout


@app.function(image=image, volumes={"/models": models.with_mount_options(read_only=True), "/jobs": jobs}, gpu=["A10", "L4"], cpu=4, memory=16 * 1024,
              timeout=3600,          # Modal's default of 300 s would cut a long meeting
              max_containers=1,      # one meeting at a time: bounds what can be spent
              scaledown_window=2,    # do not pay for an idle GPU
              block_network=True)    # private talks: the container cannot send anything anywhere
def transcribe(key: str) -> dict:
    sys.path.insert(0, "/opt/rt")
    from runner import run_job
    if not key.isalnum():
        raise ValueError("bad key")
    jobs.reload()
    cache = Path("/tmp/rt-cache")  # diarization of a private talk is not kept between jobs
    shutil.rmtree(cache, ignore_errors=True)
    cache.mkdir()
    (cache / "whisper").symlink_to("/models/rt-cache/whisper")
    env = {**os.environ, "RT_CACHE_DIR": str(cache), "HF_HUB_OFFLINE": "1", "RT_PLATFORM": "linux"}
    res = run_job(Path("/jobs") / key, f"{BIN}/rt-transcribe", env, Path("/tmp/job"), jobs.commit)
    shutil.rmtree(cache, ignore_errors=True)
    smi = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], capture_output=True, text=True)
    return {**res, "gpu": smi.stdout.strip() or None}


@app.function(image=small, volumes={"/jobs": jobs}, schedule=modal.Period(days=1), block_network=True, timeout=300)
def sweep(max_age_h: float = 24.0) -> int:
    """Delete what a lost client left behind (the client deletes every finished job itself)."""
    n = 0
    for d in Path("/jobs").iterdir():
        if d.is_dir() and time.time() - d.stat().st_mtime > max_age_h * 3600:
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    jobs.commit()
    return n


@app.local_entrypoint()
def main():
    """Fill the model volume."""
    hub = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub" / DIAR_REPO
    files = [p for p in hub.rglob("*") if p.is_file() and p.relative_to(hub).parts[0] in ("snapshots", "refs")]
    if not any("snapshots" in p.parts for p in files):
        raise SystemExit("pyannote is not in the local Hugging Face cache: run rt-prefetch on this machine first")
    with models.batch_upload(force=True) as batch:
        for p in files:
            batch.put_file(p.resolve(), f"/hf/hub/{DIAR_REPO}/{p.relative_to(hub)}")
    print(prefetch.remote())
