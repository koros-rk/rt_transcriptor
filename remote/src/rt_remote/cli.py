"""rt-transcribe-modal: same arguments, files and exit status as `rt-transcribe`, but the models
run on a Modal GPU (deploy/modal/app.py). rt-server starts it instead of the local pipeline when
RT_PIPELINE=modal.

  rt-transcribe-modal <file> -o <dir> [options]     transcribe (headless mode only)
  rt-transcribe-modal --cancel -o <dir>             drop a call left by an interrupted run
  rt-transcribe-modal --platform-info               what this is (JSON, no network)

Signals: SIGTERM cancels the call and deletes the data on Modal. SIGHUP only detaches: the call
goes on, its id stays in the call file (RT_CALL_FILE), and the next start with the same file picks
the result up. Exit status: 0 done, 1 failed, 75 detached, 143 cancelled.

Sent to Modal: the audio track and the options (hint included), under a random name. Not sent: the
file name, the user, anything else. Deleted there as soon as the job ends, whatever the outcome.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .cloud import APP, Cloud, Gone, Temporary, explain
from .runner import PROTOCOL, TERMS, TOO_MANY_ATTEMPTS

DETACHED, CANCELLED = 75, 143
POLL = 4.0
OFFLINE_S = 300  # how long Modal may be unreachable before the job fails
MAX_HOURS = float(os.environ.get("RT_MODAL_MAX_HOURS", "4"))
GPU_WAIT = float(os.environ.get("RT_MODAL_WAIT", "900"))


class Failed(Exception):
    pass


class Cancelled(Exception):
    pass


class Detached(Exception):
    pass


_signal: type[Exception] | None = None


def _on_signal(signum, _frame) -> None:
    global _signal
    if signum == signal.SIGHUP:
        _signal = _signal or Detached
    else:
        _signal = Cancelled


def check_signal() -> None:
    if _signal:
        raise _signal()


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def call(fn, *args, interruptible: bool = True, timeout: float | None = None):
    """Run a (blocking) Modal call in a thread, so that a signal is answered within 0.2 s."""
    box: dict = {}

    def run():
        try:
            box["value"] = fn(*args)
        except BaseException as e:  # noqa: BLE001  (handed to the caller below)
            box["error"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    end = time.time() + timeout if timeout else None
    while t.is_alive():
        t.join(0.2)
        if interruptible:
            check_signal()
        if end and time.time() > end:
            raise Temporary("Modal did not answer in time")
    if "error" in box:
        raise explain(box["error"]) from box["error"]
    return box.get("value")


def retry(fn, *args):
    """`call` that rides out a lost connection for OFFLINE_S."""
    end, pause = time.time() + OFFLINE_S, 2.0
    while True:
        try:
            return call(fn, *args)
        except Temporary as e:
            if time.time() > end:
                raise Failed(str(e)) from e
            log(f"{e}; trying again")
        stop = time.time() + pause
        while time.time() < stop:
            check_signal()
            time.sleep(0.2)
        pause = min(pause * 2, 30)


# ------------------------------------------------------------------ audio

def probe(src: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name",
                        "-of", "json", str(src)], capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise Failed(f"ffmpeg could not read {src.name}: " + " | ".join(r.stderr.strip().splitlines()[-2:]))
    doc = json.loads(r.stdout)
    streams = doc.get("streams", [])
    audio = [s.get("codec_name", "") for s in streams if s.get("codec_type") == "audio"]
    if not audio:
        raise Failed(f"No audio track in {src.name}")
    try:
        seconds = float(doc.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        seconds = None
    return {"codec": audio[0], "only_audio": len(streams) == 1, "seconds": seconds}


def audio_only(src: Path, info: dict, tmp: Path) -> Path:
    """The first audio track without loss: the file itself, its track copied out of a video, or
    FLAC instead of PCM."""
    pcm = info["codec"] in ("pcm_s16le", "pcm_s24le")
    if info["only_audio"] and not pcm:
        return src
    if pcm:
        out, codec = tmp / "input.flac", "flac"
    else:  # the same container family keeps its edit lists (AAC start padding)
        out, codec = tmp / ("input.mov" if src.suffix.lower() in (".mov", ".mp4", ".m4v") else "input.mka"), "copy"
    r = subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-map", "0:a:0", "-vn",
                        "-c:a", codec, str(out)], capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise Failed(f"ffmpeg could not read {src.name}: " + " | ".join(r.stderr.strip().splitlines()[-2:]))
    return out


class Mp3:
    """The mp3 for the user is made here, next to the original, while the GPU works."""

    def __init__(self, src: Path, out: Path, wanted: bool):
        self.final = out / f"{src.stem}.mp3"
        self.tmp = out / ".mp3.part"
        self.p = None
        if wanted and self.final.resolve() != src.resolve():
            self.p = subprocess.Popen(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-map",
                                       "0:a:0", "-vn", "-c:a", "libmp3lame", "-q:a", "2", "-f", "mp3", str(self.tmp)],
                                      stdin=subprocess.DEVNULL)

    def finish(self) -> None:
        while self.p and self.p.poll() is None:
            check_signal()
            time.sleep(0.2)
        if self.p and self.p.returncode == 0:
            self.tmp.replace(self.final)
        elif self.p:
            log("warning: the mp3 could not be made")

    def stop(self) -> None:
        if self.p and self.p.poll() is None:
            self.p.kill()
            self.p.wait()
        self.tmp.unlink(missing_ok=True)


# ------------------------------------------------------------------ the job

class CallFile:
    """{"key", "call_id"} of the running call; survives a restart of the server."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) and d.get("key") else {}
        except (OSError, ValueError):
            return {}

    def save(self, **d) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        tmp.replace(self.path)

    def drop(self) -> None:
        self.path.unlink(missing_ok=True)


def status(out: Path, stage: str, **extra) -> None:
    tmp = out / ".pipeline_status.tmp"
    tmp.write_text(json.dumps({"stage": stage, "time": time.time(), **extra}), encoding="utf-8")
    tmp.replace(out / "pipeline_status.json")


def discard(cloud: Cloud, cf: CallFile, state: dict, cancel: bool) -> None:
    """Best effort, within the server's 15 s between SIGTERM and SIGKILL. What cannot be deleted
    now is deleted by the app's daily sweep."""
    ok = True
    for fn, arg in ((cloud.cancel, state.get("call_id") if cancel else None), (cloud.remove, state.get("key"))):
        if arg:
            try:
                call(fn, arg, interruptible=False, timeout=6)
            except Exception as e:  # noqa: BLE001
                ok = False
                log(f"warning: clean-up on Modal: {e}")
    if ok or not cancel:
        cf.drop()


def wait(cloud: Cloud, state: dict, out: Path) -> dict:
    """Follow the call: mirror its stage and log, return the function's summary."""
    seen, started, since = 0, False, time.time()
    status(out, "waiting_gpu")

    def mirror() -> None:
        nonlocal seen, started
        st = retry(cloud.read, state["key"], "status.json")
        if st:
            started = True
            with contextlib.suppress(ValueError):
                d = json.loads(st)
                if d.get("stage") not in ("done", "failed"):  # the job is done only when the files are here
                    status(out, d.pop("stage"), **{k: v for k, v in d.items() if k != "time"})
        data = retry(cloud.read, state["key"], "pipeline.log")
        if data is not None:
            started = True
            if len(data) < seen:  # the container was replaced: the pipeline began again
                log("the GPU container was restarted; the pipeline starts over")
                seen = 0
            sys.stdout.write(data[seen:].decode("utf-8", "replace"))
            sys.stdout.flush()
            seen = len(data)

    while True:
        res = retry(cloud.poll, state["call_id"])
        mirror()
        if res is not None:
            return res
        if not started and time.time() - since > GPU_WAIT:
            raise Failed(f"no free GPU on Modal within {GPU_WAIT / 60:.0f} min")
        end = time.time() + POLL
        while time.time() < end:
            check_signal()
            time.sleep(0.2)


def fetch(cloud: Cloud, state: dict, res: dict, src: Path, out: Path) -> None:
    """Copy the results into out/ (only when complete) and put the real file name back."""
    from rt_pipeline.outputs import write_edit_request, write_outputs

    with tempfile.TemporaryDirectory(dir=out, prefix=".fetch-") as t:
        tmp = Path(t)
        for name in res["files"]:
            if Path(name).name != name or name.startswith("."):
                raise Failed(f"unexpected file name from Modal: {name!r}")
            data = retry(cloud.read, state["key"], f"out/{name}")
            if data is None:
                raise Failed(f"result file {name} is missing on Modal")
            (tmp / name).write_bytes(data)
        if not {"transcript.json", "result.json"} <= set(res["files"]):
            raise Failed("the pipeline on Modal left no transcript")
        tr = json.loads((tmp / "transcript.json").read_text(encoding="utf-8"))
        utts = tr.pop("utterances")
        tr.pop("source", None)
        write_outputs(utts, tmp, src, tr)
        for f in tmp.iterdir():
            if f.name not in ("result.json", "pipeline_status.json"):
                f.replace(out / f.name)
        result = json.loads((tmp / "result.json").read_text(encoding="utf-8"))
    write_edit_request(out, edited_by=None)
    result.update(source=str(src), out_dir=str(out), remote={"service": "modal", "gpu": res.get("gpu"),
                                                             "gpu_seconds": res.get("seconds")})
    result["files"] = sorted(p.name for p in out.iterdir()
                             if p.is_file() and not p.name.startswith(".") and p.name not in ("pipeline_status.json", "result.json"))
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


def submit(cloud: Cloud, cf: CallFile, src: Path, out: Path, args: list[str], info: dict,
           terms: bytes | None = None) -> dict:
    status(out, "upload")
    state = {"key": uuid.uuid4().hex}
    cf.save(**state)
    with tempfile.TemporaryDirectory(dir=out, prefix=".upload-") as t:
        audio = audio_only(src, info, Path(t))
        check_signal()
        name = "input" + (audio.suffix.lower() if audio.suffix[1:].isalnum() else "")
        log(f"uploading {audio.stat().st_size / 1e6:.1f} MB of audio to Modal")
        spec = json.dumps({"protocol": PROTOCOL, "file": name, "args": args}).encode()
        try:
            retry(cloud.upload, state["key"], {name: audio, "job.json": spec, **({TERMS: terms} if terms else {})})
        except (Cancelled, Detached) as e:
            # nothing is visible there until the upload is complete, but it may just have been
            discard(cloud, cf, state, cancel=False)
            raise e
    # not interruptible: an id lost here would be a paid run that nobody can stop
    try:
        state["call_id"] = call(cloud.start, state["key"], interruptible=False, timeout=60)
    except Temporary as e:
        raise Failed(str(e)) from e
    cf.save(**state)
    return state


def transcribe(cloud: Cloud, src: Path, out: Path, args: list[str], mp3: bool, cf: CallFile,
               terms: bytes | None = None) -> None:
    t0 = time.time()
    info = probe(src)
    if info["seconds"] and info["seconds"] > MAX_HOURS * 3600:
        raise Failed(f"the recording is {info['seconds'] / 3600:.1f} h long, the limit is {MAX_HOURS:g} h (RT_MODAL_MAX_HOURS)")
    state = cf.load()
    if state and not state.get("call_id"):  # interrupted before the call was made
        discard(cloud, cf, state, cancel=False)
        state = {}
    for stale in ("result.json", "word_confidence.json", "edit_terms.txt", "terms_applied.json"):  # of an earlier run, e.g. before a hint rerun
        (out / stale).unlink(missing_ok=True)
    worker = Mp3(src, out, mp3)
    running = True
    try:
        try:
            if state:
                log("picking up the call that is already running on Modal")
            else:
                state = submit(cloud, cf, src, out, args, info, terms)
            res = wait(cloud, state, out)
            running = False
            if res.get("protocol") != PROTOCOL:
                raise Failed("the app on Modal has another version: deploy deploy/modal/app.py again")
            if res["rc"] == TOO_MANY_ATTEMPTS:
                raise Failed("the GPU container was stopped several times; run the job again")
            if res["rc"] != 0:
                raise Failed(f"the pipeline on Modal failed (exit {res['rc']}); see the log above")
            status(out, "download")
            fetch(cloud, state, res, src, out)
        except Detached:
            raise
        except BaseException as e:
            discard(cloud, cf, cf.load() or state, cancel=running and not isinstance(e, Gone))
            raise
        discard(cloud, cf, state, cancel=False)
        worker.finish()
        result = out / "result.json"
        if worker.p and worker.final.exists():
            d = json.loads(result.read_text(encoding="utf-8"))
            d["files"] = sorted({*d["files"], worker.final.name})
            result.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        secs = round(time.time() - t0, 1)
        status(out, "done", seconds=secs)
        log(f"done in {secs:.0f}s ({res['seconds']:.0f}s on {res.get('gpu') or 'the GPU'}) -> {out}")
    finally:
        worker.stop()


def parse(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    ap = argparse.ArgumentParser(prog="rt-transcribe-modal", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", type=Path, nargs="?")
    ap.add_argument("-o", "--out", type=Path)
    ap.add_argument("--mode", choices=["headless", "model"], default="headless")
    ap.add_argument("--llm", help="ignored (model mode is not available on Modal)")
    ap.add_argument("--terms", type=Path)
    ap.add_argument("--no-mp3", action="store_true")
    ap.add_argument("--platform-info", action="store_true")
    ap.add_argument("--cancel", action="store_true")
    values = ("--model", "--lang", "--langs", "--prompt", "--preproc", "--speakers", "--min-speakers", "--max-speakers")
    flags = ("--no-diarize", "--overlap", "--debug")
    for f in values:
        ap.add_argument(f)
    for f in flags:
        ap.add_argument(f, action="store_true")
    a = ap.parse_args(argv)

    def get(f):
        return getattr(a, f[2:].replace("-", "_"))
    return a, [f"{f}={get(f)}" for f in values if get(f)] + [f for f in flags if get(f)]


def main(argv: list[str] | None = None, cloud: Cloud | None = None) -> int:
    global _signal
    _signal = None
    a, args = parse(sys.argv[1:] if argv is None else argv)
    if a.platform_info:
        print(json.dumps({"platform": "modal", "implemented": True, "vendor": "nvidia", "app": APP,
                          "modes": ["headless"], "default_asr": "hybrid", "max_hours": MAX_HOURS}))
        return 0
    if not a.out or not (a.input or a.cancel):
        raise SystemExit("rt-transcribe-modal: <file> and -o <dir> are required")
    out = a.out.expanduser().resolve()
    cf = CallFile(Path(os.environ.get("RT_CALL_FILE") or out / ".remote_call.json"))
    if threading.current_thread() is threading.main_thread():
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, _on_signal)
    if a.cancel:
        if state := cf.load():
            discard(cloud or Cloud(), cf, state, cancel=True)
        return 0
    if a.mode == "model":
        log("ERROR: model mode runs only with the local pipeline; use headless mode")
        return 1
    src = a.input.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    try:
        if not src.is_file():
            raise Failed(f"Not found: {src}")
        if a.terms and not a.terms.is_file():
            raise Failed(f"Not found: {a.terms}")
        transcribe(cloud or Cloud(), src, out, args, not a.no_mp3, cf, a.terms.read_bytes() if a.terms else None)
        return 0
    except Detached:
        log("detached: the call goes on at Modal")
        return DETACHED
    except Cancelled:
        log("cancelled")
        return CANCELLED
    except (Failed, Gone, Temporary) as e:
        status(out, "failed", error=str(e))
        log(f"ERROR: {e}")
        return 1


def entry() -> None:
    rc = main()
    sys.stdout.flush()
    os._exit(rc)  # a Modal call abandoned after a signal must not keep the process alive
