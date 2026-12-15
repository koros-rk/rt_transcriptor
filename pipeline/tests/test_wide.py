"""Short turns recognised with their neighbours (no models)."""

import numpy as np
import pytest

from rt_pipeline import wide
from rt_pipeline.backends.hybrid import Hybrid
from rt_pipeline.config import SR


def turns(*rows):
    return [{"start": float(s), "end": float(e), "lng": l} for s, e, l in rows]


def test_only_short_turns_with_a_neighbour_of_their_language():
    its = turns((0, 20, "uk"), (20.5, 22, "uk"), (22.2, 40, "uk"), (41, 42, "ru"), (42.5, 44, "uk"), (60, 61, "uk"))
    assert wide.windows(its, {"uk", "en"}) == [{"i": 1, "start": 14.5, "end": 28.0, "near": [1, 0, 2]}]


def test_window_takes_several_short_neighbours():
    its = turns((0, 2, "uk"), (2, 4, "uk"), (4, 6, "uk"), (6, 8, "en"))
    assert wide.windows(its, {"uk", "en"})[0] == {"i": 0, "start": 0.0, "end": 6.0, "near": [0, 1, 2]}


def test_own_words():
    its = turns((10, 20, "uk"), (20.5, 22, "uk"), (23, 30, "uk"))
    w = wide.windows(its, {"uk"})[0]
    assert w["start"] == 14.5
    # absolute times: 19, 20.6, 21.9, 22.2 (pause, nearer to the turn), 23.5
    assert wide.own_words(w, its, [4.5, 6.1, 7.4, 7.7, 9.0], 0.0) == [1, 2, 3]


@pytest.mark.parametrize("draft, heard, kept", [
    ("чого мене бачать", "чого він не бачить", "чого він не бачить"),
    ("Схоже.", "", "Схоже."),                                    # a reply is never lost
    ("раз два три чотири п'ять шість", "раз два", "раз два три чотири п'ять шість"),
    ("раз два", "раз", "раз"),
])
def test_choose(draft, heard, kept):
    assert wide.choose({"text": draft}, {"text": heard})["text"] == kept


class Whisper:
    has_lid = True

    def transcribe(self, audio, lang, prompt):
        return [{"text": "whisper"}]


class Timed:
    """Says one word per second of audio: w<value of the sample there>; alone, a short turn is misheard."""
    calls = []

    def transcribe(self, audio, lang, prompt):
        self.calls.append(len(audio) / SR)
        n = len(audio) // SR
        ws = ["почуте"] * n if n < 5 else [f"w{int(audio[int((k + .5) * SR)])}" for k in range(n)]
        return [{"text": " ".join(ws), "words": [[w, .9, "parakeet"] for w in ws], "times": [[w, k + .1] for k, w in enumerate(ws)]}]


def make(spans):
    audio = np.zeros(int(max(e for _, e, _ in spans) * SR), dtype=np.float32)
    its = turns(*spans)
    for k, it in enumerate(its):
        a, b = int(it["start"] * SR), int(it["end"] * SR)
        audio[a:b] = k
        it["chunk"] = audio[a:b]
    return audio, its


def test_hybrid_replaces_only_the_short_turn():
    audio, its = make([(0, 10, "uk"), (10, 12, "uk"), (12, 22, "uk"), (22, 23, "ru")])
    made, after, Timed.calls = [], [], []
    h = Hybrid(Whisper(), "parakeet-uk", isolate=False, make_alt=lambda: made.append(1) or Timed(), after_alt=lambda: after.append(1))
    h.prefetch(its, audio, 0.0)
    assert Timed.calls == [10, 2, 10, 14] and made == [1] and after == [1]  # one model load
    got = [h.transcribe(it["chunk"], it["lng"], None)[0] for it in its]
    assert got[1] == {"text": "w1 w1", "words": [["w1", .9, "parakeet"]] * 2}
    assert got[0]["text"] == " ".join(["w0"] * 10) and got[3]["text"] == "whisper"


def test_hybrid_keeps_the_first_text_when_the_second_pass_fails(capsys):
    class Dies(Timed):
        def transcribe(self, audio, lang, prompt):
            if len(audio) / SR == 14:
                raise RuntimeError("out of memory")
            return super().transcribe(audio, lang, prompt)
    audio, its = make([(0, 10, "uk"), (10, 12, "uk"), (12, 22, "uk")])
    h = Hybrid(Whisper(), "parakeet-uk", isolate=False, make_alt=Dies)
    h.prefetch(its, audio, 0.0)
    assert h.transcribe(its[1]["chunk"], "uk", None)[0]["text"] == "почуте почуте"
    assert "keep the text made without" in capsys.readouterr().err


def test_backend_without_word_times_is_left_alone():
    class Plain:
        def transcribe(self, audio, lang, prompt):
            return [{"text": f"{len(audio) // SR}"}]
    audio, its = make([(0, 10, "uk"), (10, 12, "uk")])
    h = Hybrid(Whisper(), "parakeet-uk", isolate=False, make_alt=Plain)
    h.prefetch(its, audio, 0.0)
    assert h.transcribe(its[1]["chunk"], "uk", None)[0]["text"] == "2"
