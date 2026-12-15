"""rt-transcribe-modal against a fake cloud (tests/fake.py) and a stub pipeline."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from rt_remote import cli, cloud
from rt_remote.runner import MAX_ATTEMPTS, TOO_MANY_ATTEMPTS, run_job

FAKE = Path(__file__).with_name("fake.py")
STUB = r'''
import json, os, pathlib, sys, time
src, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[3])
print("pipeline args", sys.argv[4:], "input", src.name, flush=True)
(out / "audio.wav").write_bytes(b"x" * 1000)
(out / "pipeline_status.json").write_text(json.dumps({"stage": "asr", "time": 1, "turns": 2}))
time.sleep(float(os.environ.get("STUB_S", "0.5")))
if os.environ.get("STUB_FAIL"): print("ERROR: boom"); sys.exit(1)
u = [{"speaker": "S1", "start": 0, "end": 1, "lang": "uk", "text": "привіт"}]
(out / "transcript.json").write_text(json.dumps({"source": str(src), "asr_model": "hybrid", "lang": "uk", "speakers": 1, "duration_sec": 1.0, "utterances": u}))
(out / "transcript.md").write_text("# " + src.name)
(out / "result.json").write_text(json.dumps({"mode": "headless", "platform": "linux", "source": str(src), "files": []}))
(out / "pipeline_status.json").write_text(json.dumps({"stage": "done", "time": 2}))
'''


@pytest.fixture
def box(tmp_path):
    stub = tmp_path / "pipe.py"
    stub.write_text(STUB)
    exe = tmp_path / "pipe"
    exe.write_text(f"#!/bin/sh\nexec {sys.executable} {stub} \"$@\"\n")
    exe.chmod(0o755)
    src = tmp_path / "Моя зустріч.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", "-c:a", "libopus", str(src)], check=True)
    (tmp_path / "job").mkdir()
    return tmp_path


def start(box, *args, src="Моя зустріч.webm", **env):
    e = {**os.environ, "FAKE_PIPELINE": str(box / "pipe"), "RT_CALL_FILE": str(box / "job" / "remote_call.json"), **env}
    cmd = [sys.executable, str(FAKE), str(box / "cloud"), str(box / src), "-o", str(box / "job" / "out"), *args]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=e)


def left(box):
    """What is still stored "on Modal"."""
    return [p for p in (box / "cloud" / "jobs").rglob("*") if p.is_file()]


def wait_stage(box, stage):
    f = box / "job" / "out" / "pipeline_status.json"
    for _ in range(200):
        if f.exists() and json.loads(f.read_text())["stage"] == stage:
            return
        time.sleep(0.05)
    raise AssertionError(f"no stage {stage}")


def starts(box):
    return (box / "cloud" / "starts").read_text().splitlines()


def test_job(box):
    p = start(box, "--prompt=-назви", "--speakers=2", "--mode=headless")
    text, _ = p.communicate(timeout=30)
    out = box / "job" / "out"
    assert p.returncode == 0, text
    assert "'--prompt=-назви', '--speakers=2', '--no-mp3'" in text and "input input.webm" in text
    assert json.loads((out / "transcript.json").read_text())["source"].endswith("Моя зустріч.webm")
    assert "Моя зустріч.webm" in (out / "transcript.md").read_text()
    res = json.loads((out / "result.json").read_text())
    assert res["remote"]["gpu"] == "fake" and "Моя зустріч.mp3" in res["files"] and "edit_rules.md" in res["files"]
    assert json.loads((out / "pipeline_status.json").read_text())["stage"] == "done"
    assert not list(out.glob(".*")) and not list(out.glob("*.wav"))
    assert left(box) == [] and not (box / "job" / "remote_call.json").exists()


def test_terms_are_sent(box):
    (box / "names.txt").write_text("TkPhone = тікейфон\n", encoding="utf-8")
    p = start(box, "--terms", str(box / "names.txt"))
    text, _ = p.communicate(timeout=30)
    assert p.returncode == 0, text
    assert "'--terms', '" in text and "in/terms.txt', '--no-mp3'" in text
    assert left(box) == []


def test_failure_cleans_up(box):
    p = start(box, STUB_FAIL="1")
    text, _ = p.communicate(timeout=30)
    assert p.returncode == 1 and "boom" in text and "failed (exit 1)" in text.splitlines()[-1]
    assert left(box) == [] and not (box / "job" / "remote_call.json").exists()


def test_cancel(box):
    p = start(box, STUB_S="30")
    wait_stage(box, "asr")
    t = time.time()
    p.send_signal(signal.SIGTERM)
    p.communicate(timeout=15)
    assert p.returncode == 143 and time.time() - t < 5
    assert (box / "cloud" / "cancelled").exists() and left(box) == []
    assert not (box / "job" / "remote_call.json").exists()


def test_detach_and_resume(box):
    p = start(box, STUB_S="3")
    wait_stage(box, "asr")
    p.send_signal(signal.SIGHUP)
    p.communicate(timeout=15)
    assert p.returncode == 75 and (box / "job" / "remote_call.json").exists()
    p = start(box)
    text, _ = p.communicate(timeout=30)
    assert p.returncode == 0 and "picking up" in text and len(starts(box)) == 1
    assert (box / "job" / "out" / "transcript.txt").exists() and left(box) == []


def test_lost_connection_is_ridden_out(box):
    (box / "cloud").mkdir()
    (box / "cloud" / "fail").write_text("2")
    p = start(box)
    text, _ = p.communicate(timeout=40)
    assert p.returncode == 0 and "trying again" in text


def test_refused_before_anything_is_sent(box):
    (box / "x.webm").write_bytes(b"not audio")
    for kw, args in (({"src": "x.webm"}, []), ({}, ["--mode=model"]), ({"RT_MODAL_MAX_HOURS": "0.0001"}, [])):
        p = start(box, *args, **kw)
        text, _ = p.communicate(timeout=20)
        assert p.returncode == 1 and "ERROR" in text
    assert not (box / "cloud" / "starts").exists() and left(box) == []


def test_crash_loop_is_stopped(tmp_path):
    job = tmp_path / "k"
    (job / "in").mkdir(parents=True)
    (job / "in" / "job.json").write_text(json.dumps({"protocol": 1, "file": "a", "args": []}))
    (job / "attempt").write_text(str(MAX_ATTEMPTS))
    assert run_job(job, "/nonexistent", {}, tmp_path / "w", lambda: None)["rc"] == TOO_MANY_ATTEMPTS


def test_audio_is_sent_without_loss(tmp_path):
    raw = tmp_path / "a.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=3:a=0.3", "-ar", "48000", "-c:a", "pcm_s16le", str(raw)], check=True)
    vid = tmp_path / "v.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=3", "-i", str(raw), "-c:v", "mpeg4", "-c:a", "aac", str(vid)], check=True)

    def pcm(p):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                              capture_output=True, check=True).stdout
    for src in (raw, vid):
        got = cli.audio_only(src, cli.probe(src), tmp_path)
        assert got != src and pcm(got) == pcm(src)


def test_errors_are_sorted():
    from modal import exception as me
    assert isinstance(cloud.explain(me.ConnectionError("x")), cloud.Temporary)
    for e in (me.AuthError("x"), me.NotFoundError("x"), me.FunctionTimeoutError("x"), me.RemoteError("x")):
        assert isinstance(cloud.explain(e), cloud.Gone)
