"""Word confidence: grouping, packing, file hand-off; the transcript never changes."""
import json
from types import SimpleNamespace

import numpy as np
import pytest

from rt_pipeline import confidence as C
from rt_pipeline.outputs import low_confidence_rows, write_edit_request, write_outputs, write_word_confidence
from rt_pipeline.turns import group_utterances


class FakeTok:
    eot = 100

    def split_to_word_tokens(self, tokens):
        # tokens 1..: each id is one word; id 7 is "," (punctuation, merged into the previous word)
        words = [{7: ","}.get(t, f" w{t}") for t in tokens[:-1]] + ["<eot>"]
        return words, [[t] for t in tokens]


def test_whisper_words_grouped_per_window_and_segment():
    try:
        from mlx_whisper.timing import WordTiming, merge_punctuations
    except ImportError:
        whisper_timing = pytest.importorskip("whisper.timing")
        WordTiming, merge_punctuations = whisper_timing.WordTiming, whisper_timing.merge_punctuations
    segs = [{"seek": 0, "tokens": [50365, 1, 2, 50400]}, {"seek": 0, "tokens": [3, 7]},
            {"seek": 3000, "tokens": [4, 5, 101]}]
    calls = []

    def probs(seek, toks):
        calls.append((seek, toks))
        return np.array([0.1 * t for t in toks])

    out = C.whisper_segment_words(segs, probs, FakeTok(), WordTiming, merge_punctuations)
    assert calls == [(0, [1, 2, 3, 7]), (3000, [4, 5])]  # one pass per window, timestamps/eot dropped
    assert out[0] == [("w1", 0.1), ("w2", 0.2)]
    assert out[1] == [("w3,", 0.3)]  # punctuation merged, the word keeps its own probability
    assert out[2] == [("w4", 0.4), ("w5", 0.5)]


def test_sentencepiece_words():
    assert C.sentencepiece_words(["▁При", "віт", "▁світ", "▁", "!"], [0.9, 0.5, 1.0, 0.2, 0.4]) == \
        [("Привіт", 0.7), ("світ", 1.0), ("!", 0.3)]


def test_grouping_and_files_keep_transcript_identical(tmp_path):
    chunks = [{"speaker": "S1", "start": 0.0, "end": 1.0, "lang": "uk", "text": "добрий день",
               "_words": [["добрий", 0.95, "parakeet"], ["день", 0.4, "parakeet"]]},
              {"speaker": "S1", "start": 1.2, "end": 2.0, "lang": "ru", "text": "как дела",
               "_words": [["как", 0.99, "whisper"], ["дела", 0.7, "whisper"]]},
              {"speaker": "S2", "start": 3.0, "end": 4.0, "lang": "en", "text": "fine"}]
    utts = group_utterances(chunks)
    assert chunks[0]["_words"] == [["добрий", 0.95, "parakeet"], ["день", 0.4, "parakeet"]]  # not mutated
    assert [len(u.get("_words", [])) for u in utts] == [4, 0]
    write_word_confidence(tmp_path, utts)
    assert all("_words" not in u for u in utts)
    write_outputs(utts, tmp_path, tmp_path / "a.wav", {"asr_model": "m", "lang": "x", "speakers": 2, "duration_sec": 4})
    assert "_words" not in (tmp_path / "transcript.json").read_text(encoding="utf-8")
    doc = json.loads((tmp_path / "word_confidence.json").read_text(encoding="utf-8"))
    assert [u["i"] for u in doc["utterances"]] == [0, 1] and doc["low_threshold"] == C.LOW_CONF
    assert low_confidence_rows(tmp_path) == ["0\tдень(0.40) дела(0.70)"]
    write_edit_request(tmp_path, None)
    assert (tmp_path / "edit_confidence.tsv").read_text(encoding="utf-8") == "0\tдень(0.40) дела(0.70)\n"
    assert "edit_confidence.tsv" in json.loads((tmp_path / "edit_request.json").read_text(encoding="utf-8"))["confidence"]


def test_no_scores_no_files(tmp_path):
    utts = [{"speaker": "S1", "start": 0, "end": 1, "lang": "uk", "text": "x"}]
    write_word_confidence(tmp_path, utts)
    assert not (tmp_path / "word_confidence.json").exists()
    write_outputs(utts, tmp_path, tmp_path / "a.wav", {"asr_model": "m", "lang": "x", "speakers": 1, "duration_sec": 1})
    write_edit_request(tmp_path, None)
    assert not (tmp_path / "edit_confidence.tsv").exists()
    assert "confidence" not in json.loads((tmp_path / "edit_request.json").read_text(encoding="utf-8"))


def test_hook_failure_never_breaks_segments(monkeypatch):
    from rt_pipeline import confidence_hooks as H
    segs = [{"text": "a", "words": [["a", 1.0, "whisper"]]}]

    def boom(segments, *a):
        raise RuntimeError("no logits")
    H.add_words_safely(boom, segs)
    assert segs == [{"text": "a"}]
    monkeypatch.setenv("RT_WORD_CONFIDENCE", "0")
    H.add_words_safely(lambda s: pytest_fail(), [{"text": "b"}])


def pytest_fail():
    raise AssertionError("must not be called when disabled")
