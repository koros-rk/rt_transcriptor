import json
import types

import numpy as np
import pytest

from rt_pipeline.backends import hybrid as hy
from rt_pipeline.backends.hybrid import Hybrid


class Primary:
    has_lid = True

    def __init__(self):
        self.calls = []

    def lang_probs(self, audio, allowed):
        return {l: 1 / len(allowed) for l in allowed}

    def transcribe(self, audio, lang, prompt):
        self.calls.append(lang)
        return [{"text": f"whisper-{lang}", "no_speech_prob": 0.1, "avg_logprob": -0.2}]


class Alt:
    def transcribe(self, audio, lang, prompt):
        assert lang is None and prompt is None  # same call as the child worker
        return [{"text": f"alt{len(audio)}"}, {"text": "x"}]


def items():
    return [{"chunk": np.zeros(n, dtype=np.float32), "lng": l} for n, l in ((10, "uk"), (20, "ru"), (30, "en"))]


def test_in_process_routes_alt_langs():
    p, freed, after = Primary(), [], []
    h = Hybrid(p, "parakeet-uk", isolate=False, make_alt=Alt, free_primary=lambda: freed.append(1),
               after_alt=lambda: after.append(1))
    its = items()
    h.prefetch(its)
    assert freed == [1] and after == [1]
    out = [h.transcribe(it["chunk"], it["lng"], None)[0]["text"] for it in its]
    assert out == ["alt10 x", "whisper-ru", "alt30 x"]
    assert p.calls == ["ru"]


@pytest.mark.parametrize("exc", [RuntimeError("HIP out of memory"), MemoryError()])
def test_in_process_failure_falls_back(exc, capsys):
    def boom():
        raise exc
    p, after = Primary(), []
    h = Hybrid(p, "parakeet-uk", isolate=False, make_alt=boom, after_alt=lambda: after.append(1))
    its = items()
    h.prefetch(its)
    assert after == [1]
    assert [h.transcribe(it["chunk"], it["lng"], None)[0]["text"] for it in its] == \
        ["whisper-uk", "whisper-ru", "whisper-en"]
    assert "these turns fall back to Whisper" in capsys.readouterr().err


def test_no_alt_turns_skips_everything():
    h = Hybrid(Primary(), "parakeet-uk", isolate=False, make_alt=lambda: pytest.fail("loaded"),
               free_primary=lambda: pytest.fail("freed"))
    h.prefetch([{"chunk": np.zeros(5), "lng": "ru"}])


def test_in_process_needs_factory():
    with pytest.raises(ValueError):
        Hybrid(Primary(), "parakeet-uk", isolate=False)


def _fake_run(texts=None, code=0, seen=None):
    def run(cmd):
        assert cmd[-4:-2] == ["asr", "parakeet-uk"]
        npz, out = cmd[-2], cmd[-1]
        n = len(np.load(npz).files)
        if seen is not None:
            seen.append(n)
        if code == 0:
            with open(out, "w") as f:
                json.dump(texts if texts is not None else [f"t{i}" for i in range(n)], f)
        return types.SimpleNamespace(returncode=code)
    return run


def test_isolated_child(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(hy.subprocess, "run", _fake_run(seen=seen))
    h = Hybrid(Primary(), "parakeet-uk", isolate=True)
    its = items()
    h.prefetch(its)
    assert seen == [2]
    assert [h.transcribe(it["chunk"], it["lng"], None)[0]["text"] for it in its] == ["t0", "whisper-ru", "t1"]
    # the mac log line is unchanged
    assert "  parakeet-uk: 2 of 3 turns (en/uk)" in capsys.readouterr().err


@pytest.mark.parametrize("run", [_fake_run(code=1), _fake_run(texts=["only one"])])
def test_isolated_child_failure(monkeypatch, run, capsys):
    monkeypatch.setattr(hy.subprocess, "run", run)
    h = Hybrid(Primary(), "parakeet-uk", isolate=True)
    its = items()
    h.prefetch(its)
    assert h.transcribe(its[0]["chunk"], "uk", None)[0]["text"] == "whisper-uk"
    assert "worker failed" in capsys.readouterr().err


def test_words_travel_through_both_routes(monkeypatch):
    class AltW:
        def transcribe(self, audio, lang, prompt):
            return [{"text": "uk", "words": [["uk", 0.5, "parakeet"]]}]
    h = Hybrid(Primary(), "parakeet-uk", isolate=False, make_alt=AltW)
    its = items()
    h.prefetch(its)
    assert h.transcribe(its[0]["chunk"], "uk", None) == [{"text": "uk", "words": [["uk", 0.5, "parakeet"]]}]
    # child worker: new dict format and the old plain-text format both work
    monkeypatch.setattr(hy.subprocess, "run", _fake_run(texts=[{"text": "a", "words": [["a", 0.9, "parakeet"]]}, "b"]))
    h2 = Hybrid(Primary(), "parakeet-uk", isolate=True)
    its = items()
    h2.prefetch(its)
    assert h2.transcribe(its[0]["chunk"], "uk", None) == [{"text": "a", "words": [["a", 0.9, "parakeet"]]}]
    assert h2.transcribe(its[2]["chunk"], "en", None) == [{"text": "b"}]
