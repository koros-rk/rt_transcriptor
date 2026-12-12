"""Does the pipeline run on NVIDIA, how fast, how well, and what does it cost? (plan P5)

Runs the headless pipeline (pyannote, openai-whisper turbo, Parakeet UK; torch + CUDA from the
repo's lock, `--extra cuda`) on Modal GPUs with the PUBLIC eval samples and stores the results
like a normal eval run, so `pipeline/eval/evaluate.py` can score and compare them.

    uv run --no-project --with modal modal run deploy/modal/nvidia_check.py --only fl06_uk_en_2spk
    uv run --no-project --with modal modal run deploy/modal/nvidia_check.py --gpus L4,A10

What leaves this machine: the pipeline source (tracked files only), the public samples named
fl*/cs*/vn*/ami*, and the pyannote model from the local Hugging Face cache (it is gated; copying it
needs no token in the cloud). Never real01 (a private interview), recordings, or any token.

Not covered: model mode (llama.cpp) and the Docker image itself (`GPU=cuda`): Modal builds
images in its own way. See README.md beside this file.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import modal

APP = "rt-nvidia-check"
VOLUME = "rt-nvidia-check"
PUBLIC = re.compile(r"(fl|cs|vn|ami)\d\d_\w+")
DIAR_REPO = "models--pyannote--speaker-diarization-community-1"
CPU, MEMORY_GIB = 4, 16
# $ per second, modal.com/pricing on 2026-12-12; only for the estimate printed at the end
GPU_PRICE = {"T4": 0.000150, "L4": 0.000206, "A10": 0.000275, "L40S": 0.000553, "A100": 0.000608}
CPU_PRICE, GIB_PRICE = 0.0000131, 0.00000222
EVAL = Path.home() / ".cache" / "video-transcribe-eval"


def tracked_pipeline() -> str:
    """The committed pipeline sources in a temporary folder: local files (eval set, venv, notes)
    can never slip into the image."""
    repo = Path(__file__).resolve().parents[2]
    out = tempfile.mkdtemp(prefix="rt-modal-")
    tar = subprocess.run(["git", "-C", str(repo), "archive", "HEAD", "pipeline/pyproject.toml", "pipeline/uv.lock",
                          "pipeline/.python-version", "pipeline/src"], check=True, capture_output=True).stdout
    subprocess.run(["tar", "-xf", "-", "-C", out], input=tar, check=True)
    return out + "/pipeline"


app = modal.App(APP)
volume = modal.Volume.from_name(VOLUME, create_if_missing=True)
image = modal.Image.from_registry("ubuntu:24.04", add_python="3.13")
if modal.is_local():  # the module is imported again inside the container, where the image exists
    image = (
        image.apt_install("ca-certificates", "ffmpeg", "libgomp1")
        .pip_install("uv==0.11.28")
        .add_local_dir(tracked_pipeline(), "/opt/rt/pipeline", copy=True)
        # Modal's builders point uv at their own PyPI mirror; with another index URL than the one in
        # uv.lock, --locked refuses the lock as outdated
        .run_commands("cd /opt/rt/pipeline && env -u UV_INDEX_URL -u UV_INDEX -u UV_EXTRA_INDEX_URL UV_LINK_MODE=copy "
                      "uv sync --default-index https://pypi.org/simple --locked --no-dev --extra cuda "
                      "--managed-python -p 3.13")
        .env({"HF_HOME": "/models/hf", "HF_HUB_DISABLE_PROGRESS_BARS": "1", "PYTHONUNBUFFERED": "1"})
    )
BIN = "/opt/rt/pipeline/.venv/bin"


@app.function(image=image, volumes={"/models": volume}, timeout=1800, cpu=2, memory=4096, max_containers=1)
def prefetch() -> str:
    """The public models (about 4 GB), once; the gated one was uploaded from this machine's cache."""
    r = subprocess.run([f"{BIN}/rt-prefetch"], env={**os.environ, "RT_CACHE_DIR": "/models/rt-cache",
                                                    "RT_PLATFORM": "linux"}, capture_output=True, text=True)
    volume.commit()
    if r.returncode:
        raise RuntimeError("rt-prefetch failed:\n" + (r.stdout + r.stderr)[-3000:])
    return r.stdout


class VramPeak(threading.Thread):
    """Peak memory of the whole device, sampled twice a second."""

    def __init__(self):
        super().__init__(daemon=True)
        self.peak, self.stop = 0, threading.Event()

    def run(self) -> None:
        while not self.stop.wait(0.5):
            r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                               capture_output=True, text=True)
            if r.returncode == 0:
                self.peak = max(self.peak, int(r.stdout.split()[0]))


def transcribe(command: str, wav: Path, out: Path, env: dict) -> dict:
    """One headless run; returns the files the evaluator needs, the log and the seconds it took."""
    t0 = time.time()
    r = subprocess.run([command, str(wav), "-o", str(out), "--no-mp3"], env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, errors="replace")
    files = {n: (out / n).read_text(encoding="utf-8") for n in ("transcript.json", "transcript.txt", "result.json")
             if (out / n).exists()}
    return {"ok": r.returncode == 0 and "transcript.json" in files, "seconds": time.time() - t0,
            "log": r.stdout[-20000:], "files": files}


def problems(log: str) -> list[str]:
    """Log lines that mean the GPU was not really used, though the job succeeded."""
    return [ln.strip()[:300] for ln in log.splitlines()
            if re.search(r"fall(ing)? back|on cpu|out of memory|CUDA error|no kernel image|not compatible", ln, re.I)]


@app.function(image=image, volumes={"/models": volume}, gpu="L4", timeout=3600, cpu=CPU, memory=MEMORY_GIB * 1024,
              max_containers=1, scaledown_window=2)  # a generator is never retried: no surprise costs
def check(names: list[str]):
    """Yields one result per sample, so an interrupted run keeps what is done."""
    cache = Path("/tmp/rt-cache")  # not on the volume: cached diarization would fake the next GPU's time
    cache.mkdir(exist_ok=True)
    if not (cache / "whisper").exists():
        (cache / "whisper").symlink_to("/models/rt-cache/whisper")
    env = {**os.environ, "RT_CACHE_DIR": str(cache), "HF_HUB_OFFLINE": "1"}
    info = subprocess.run([f"{BIN}/rt-transcribe", "--platform-info"], env=env, capture_output=True, text=True)
    smi = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                         capture_output=True, text=True)
    yield {"platform_info": info.stdout or info.stderr[-3000:], "nvidia_smi": smi.stdout.strip() or smi.stderr}
    for name in names:
        vram = VramPeak()
        vram.start()
        res = transcribe(f"{BIN}/rt-transcribe", Path("/models/samples") / f"{name}.wav", Path("/tmp/out") / name, env)
        vram.stop.set()
        yield {"name": name, "vram_mib": vram.peak, **res}


def upload(names: list[str]) -> None:
    """Puts what is missing on the volume: the samples and the gated model."""
    hub = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub" / DIAR_REPO
    model = [(p, f"/hf/hub/{DIAR_REPO}/{p.relative_to(hub)}") for p in hub.rglob("*")
             if p.is_file() and p.relative_to(hub).parts[0] in ("snapshots", "refs")]  # blobs: the same files again
    if not any("/snapshots/" in dst for _, dst in model):
        raise SystemExit("pyannote is not in the local Hugging Face cache: run rt-prefetch on this machine first")
    def present(path: str) -> set[str]:
        try:
            return {e.path.lstrip("/") for e in volume.iterdir(path, recursive=True)}
        except Exception:  # noqa: BLE001  (the folder does not exist yet)
            return set()
    have = present("/samples") | present("/hf/hub/" + DIAR_REPO)
    files = [(EVAL / "samples" / n / "audio.wav", f"/samples/{n}.wav") for n in names] + model
    todo = [(src.resolve(), dst) for src, dst in files if dst.lstrip("/") not in have]
    if todo:
        print(f"uploading {len(todo)} files, {sum(s.stat().st_size for s, _ in todo) / 1e6:.0f} MB")
        with volume.batch_upload(force=True) as batch:
            for src, dst in todo:
                batch.put_file(src, dst)


def pick(only: str) -> list[str]:
    names = sorted(p.name for p in (EVAL / "samples").iterdir() if (p / "audio.wav").exists())
    if only:
        wanted = [n.strip() for n in only.split(",") if n.strip()]
        if unknown := [n for n in wanted if n not in names]:
            raise SystemExit(f"no such samples: {', '.join(unknown)}")
        names = wanted
        if private := [n for n in names if not PUBLIC.fullmatch(n)]:
            raise SystemExit(f"not a public sample, it stays on this machine: {', '.join(private)}")
    return [n for n in names if PUBLIC.fullmatch(n)]


def duration(name: str) -> float:
    import wave
    with wave.open(str(EVAL / "samples" / name / "audio.wav")) as w:
        return w.getnframes() / w.getframerate()


def save(run: Path, res: dict, audio: float) -> str:
    out = run / res["name"]
    out.mkdir(parents=True, exist_ok=True)
    for n, text in res["files"].items():
        (out / n).write_text(text, encoding="utf-8")
    (out / "log.txt").write_text(res["log"], encoding="utf-8")
    (out / "rtf.txt").write_text(str(res["seconds"] / audio))
    line = f"  {res['name']:28} {'ok' if res['ok'] else 'FAILED':6} {audio:5.0f} s audio  {res['seconds']:5.0f} s  " \
           f"RTF {res['seconds'] / audio:.3f}  VRAM {res['vram_mib'] / 1024:.1f} GiB"
    return "\n".join([line, *(f"      ! {p}" for p in problems(res["log"])[:3])])


@app.local_entrypoint()
def main(gpus: str = "L4", only: str = "", run: str = "modal"):
    names = pick(only)
    print(f"{len(names)} public samples, {sum(map(duration, names)) / 60:.0f} min of audio; GPUs: {gpus}")
    upload(names)
    print(prefetch.remote())
    for gpu in [g.strip() for g in gpus.split(",") if g.strip()]:
        folder = EVAL / "runs" / f"{run}-{gpu.lower()}"
        folder.mkdir(parents=True, exist_ok=True)
        print(f"\n== {gpu}")
        t0, audio, busy, failed = time.time(), 0.0, 0.0, 0
        for res in check.with_options(gpu=gpu).remote_gen(names):
            if "platform_info" in res:
                (folder / "platform_info.json").write_text(res["platform_info"], encoding="utf-8")
                print("  " + res["nvidia_smi"])
                continue
            secs = duration(res["name"])
            audio, busy, failed = audio + secs, busy + res["seconds"], failed + (not res["ok"])
            print(save(folder, res, secs), flush=True)
        if busy:
            rate = GPU_PRICE.get(gpu, 0) + CPU * CPU_PRICE + MEMORY_GIB * GIB_PRICE
            price = f"${rate * busy / audio * 3600:.2f} per hour of audio" if gpu in GPU_PRICE else "price unknown"
            print(f"  total: {audio / 60:.0f} min of audio in {busy / 60:.1f} min (RTF {busy / audio:.3f}), about {price}; "
                  f"{failed} failed; {time.time() - t0:.0f} s with start-up and image build")
        print(f"  score:  uv run pipeline/eval/evaluate.py --run {folder.name} --score-only")
    print(f"\nclean up when done:  modal volume delete {VOLUME}")
