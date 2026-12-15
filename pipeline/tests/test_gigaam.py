"""Russian turns in GigaAM: routing, fallback to Whisper, the network lock, the pinned code (no model)."""

import json
import subprocess
import sys
import types

import numpy as np
import pytest

from rt_pipeline import netlock, platforms
from rt_pipeline.backends import gigaam
from rt_pipeline.backends import hybrid as hy
from rt_pipeline.backends.hybrid import Hybrid
from rt_pipeline.config import SR


class Whisper:
    has_lid = True

    def transcribe(self, audio, lang, prompt):
        return [{"text": f"whisper-{lang}"}]


class Alt:
    def transcribe(self, audio, lang, prompt):
        return [{"text": "alt"}]


def items():
    return [{"chunk": np.full(10 * SR, k, dtype=np.float32), "lng": l, "start": 10. * k, "end": 10. * k + 10}
            for k, l in enumerate(("uk", "ru", "pl", "ru"))]


def child(monkeypatch, code=0):
    seen = []

    def run(cmd):
        seen.append(cmd[cmd.index("asr") + 1])
        n = len(np.load(cmd[-2]).files)
        if code == 0:
            with open(cmd[-1], "w") as f:
                json.dump([{"text": f"giga{i}", "words": [], "times": []} for i in range(n)], f)
        return types.SimpleNamespace(returncode=code)
    monkeypatch.setattr(hy.subprocess, "run", run)
    return seen


def texts(h, its):
    h.prefetch(its, np.zeros(40 * SR, dtype=np.float32), 0.0)
    return [h.transcribe(it["chunk"], it["lng"], None)[0]["text"] for it in its]


def test_russian_goes_to_gigaam_in_a_child(monkeypatch):
    seen = child(monkeypatch)
    h = Hybrid(Whisper(), "parakeet-uk", isolate=False, make_alt=Alt, ru="gigaam")
    assert texts(h, items()) == ["alt", "giga0", "whisper-pl", "giga1"] and seen == ["gigaam"]


def test_russian_only_recording(monkeypatch):
    child(monkeypatch)
    h = Hybrid(Whisper(), "parakeet-uk", isolate=False, make_alt=lambda: pytest.fail("loaded"), ru="gigaam")
    assert texts(h, items()[1:2]) == ["giga0"]


def test_failure_falls_back_to_whisper(monkeypatch, capsys):
    child(monkeypatch, code=1)
    h = Hybrid(Whisper(), "parakeet-uk", isolate=False, make_alt=Alt, ru="gigaam")
    assert texts(h, items()) == ["alt", "whisper-ru", "whisper-pl", "whisper-ru"]
    assert "gigaam worker failed" in capsys.readouterr().err


def test_default_and_the_whisper_switch(monkeypatch):
    from rt_pipeline.platforms import linux
    linux._torch_profile.cache_clear()
    monkeypatch.setenv("RT_PLATFORM", "linux")
    monkeypatch.setenv("RT_GPU_PROFILE", "rocm")
    p = platforms.get_platform()
    assert p.make_backend("hybrid").ru == "gigaam"
    assert p.make_backend("hybrid:turbo:parakeet-uk").ru is None
    assert "gigaam" not in p.asr_backends()
    linux._torch_profile.cache_clear()


def test_changed_model_code_is_refused(tmp_path):
    f = tmp_path / "modeling_gigaam.py"
    f.write_text("raise SystemExit('must not run')")
    with pytest.raises(RuntimeError, match="not the reviewed file"):
        gigaam._load_code(f)


def test_network_is_really_gone_in_the_child():
    code = ("import socket, subprocess, sys\n"
            "from rt_pipeline import netlock\n"
            "assert netlock.reachable()\n" if sys.platform == "linux" else "from rt_pipeline import netlock\nimport subprocess, sys\n")
    code += ("netlock.lock()\nassert not netlock.reachable()\n"
             "r = subprocess.run([sys.executable, '-c', 'import socket; socket.create_connection((\"127.0.0.1\", 9), 1)'],"
             " capture_output=True, text=True)\n"
             "assert 'PermissionError' in r.stderr, r.stderr\nprint('locked')")
    r = subprocess.run(netlock.wrap([sys.executable, "-c", code]), capture_output=True, text=True)
    assert r.stdout.strip() == "locked", r.stderr


def test_lock_refuses_when_the_network_stays(monkeypatch):
    monkeypatch.setattr(netlock.sys, "platform", "other")
    monkeypatch.setattr(netlock, "reachable", lambda: True)
    with pytest.raises(netlock.NotLocked):
        netlock.lock()
