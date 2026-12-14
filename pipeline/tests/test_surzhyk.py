"""Surzhyk routing by words, loop handling, context hygiene (no models: fake backends)."""

import numpy as np
import pytest

from rt_pipeline import asr
from rt_pipeline.backends.hybrid import Hybrid
from rt_pipeline.config import SR
from rt_pipeline.filters import is_loop
from rt_pipeline.words import RU_WORDS, UK_WORDS, mostly_ukrainian

LOOP = "Погода. " * 50


@pytest.mark.parametrize("text,uk", [
    ("треба вже купити квитки через Booking і зробити чекін", True),
    ("ну вот, короче, дощ вже закінчився, але дуже холодно", True),
    ("сейчас нужно посмотреть, что там получается", False),
    ("deploy the backend", False),         # English words do not vote
    ("ну так", False),                     # words of both languages do not vote
    ("зараз сейчас", False),               # a tie
    ("завтра поїдемо, хорошо, посмотрим погоду, бо зараз дощ, когда", False),  # 3 to 2 is too close
    ("", False),
])
def test_mostly_ukrainian(text, uk):
    assert mostly_ukrainian(text) is uk


def test_word_lists_are_disjoint():
    assert not UK_WORDS & RU_WORDS


def test_is_loop():
    assert is_loop(LOOP)
    assert not is_loop("да да да")
    assert not is_loop("сегодня мы обсудим план работы на неделю и бюджет проекта")


class Whisper:
    """LID says Russian for chunks filled with 0.5; transcribe() is scripted."""
    has_lid = True

    def __init__(self, script=None):
        self.calls, self.script = [], script or (lambda n, prompt: "текст номер %d" % n)

    def lang_probs(self, audio, allowed):
        ru = audio.max() > 0.4
        return {"uk": 0.03 if ru else 0.97, "ru": 0.97 if ru else 0.03, "en": 0.0}

    def transcribe(self, audio, lang, prompt):
        self.calls.append((lang, prompt))
        r = self.script(len(self.calls), prompt)
        text, lp = r if isinstance(r, tuple) else (r, -0.2)
        return [{"text": text, "no_speech_prob": 0.0, "avg_logprob": lp}]


class Draft:
    def __init__(self, texts):
        self.texts = iter(texts)

    def transcribe(self, audio, lang, prompt):
        return [{"text": next(self.texts)}]


def run(monkeypatch, be, kinds, **kw):
    """kinds: one letter per 5 s turn, u = LID Ukrainian, r = LID Russian."""
    audio = np.concatenate([np.full(5 * SR, 0.5 if k == "r" else 0.1, dtype=np.float32) for k in kinds])
    turns = [(5.0 * i, 5.0 * i + 5, "S") for i in range(len(kinds))]
    monkeypatch.setattr(asr, "get_platform", lambda: type("P", (), {"make_backend": lambda *a: be})())
    return asr.transcribe_turns(audio, turns, "fake", kw.pop("lang", None), ["uk", "ru", "en"], None,
                                pad_s=0, context=True, **kw)


def hybrid(whisper, drafts, **kw):
    return Hybrid(whisper, "parakeet-uk", isolate=False, make_alt=lambda: Draft(drafts), **kw)


def test_surzhyk_turn_moves_to_ukrainian(monkeypatch):
    w = Whisper()
    # the alt backend gets the Ukrainian turn first, then the turns to check
    out = run(monkeypatch, hybrid(w, ["добрий день", "треба це зробити", "сейчас нужно посмотреть"]), "urr")
    assert [(u["lang"], u["text"]) for u in out] == [
        ("uk", "добрий день"), ("uk", "треба це зробити"), ("ru", "текст номер 1")]


def test_russian_speaker_is_not_checked(monkeypatch):
    w = Whisper()
    h = Hybrid(w, "parakeet-uk", isolate=False, make_alt=lambda: pytest.fail("draft made"))
    assert {u["lang"] for u in run(monkeypatch, h, "rrrr")} == {"ru"}


def test_forced_language_is_kept(monkeypatch):
    h = Hybrid(Whisper(), "parakeet-uk", isolate=False, make_alt=lambda: pytest.fail("draft made"))
    assert {u["lang"] for u in run(monkeypatch, h, "ur", lang="ru")} == {"ru"}


def test_failed_draft_leaves_russian(monkeypatch):
    def boom():
        raise RuntimeError("out of memory")
    out = run(monkeypatch, Hybrid(Whisper(), "parakeet-uk", isolate=False, make_alt=boom), "ur")
    assert [u["lang"] for u in out] == ["uk", "ru"]


def test_loop_is_repeated_without_context(monkeypatch):
    w = Whisper(lambda n, prompt: LOOP if n == 2 else f"фраза {n}")
    out = run(monkeypatch, w, "rrr")
    assert [u["text"] for u in out] == ["фраза 1", "фраза 3", "фраза 4"]
    assert w.calls[1][1].strip() == "фраза 1" and w.calls[2][1] is None
    assert "Погода" not in w.calls[3][1]


def test_loop_without_context_is_dropped(monkeypatch):
    w = Whisper(lambda n, prompt: LOOP if n == 1 else "дальше")
    assert [u["text"] for u in run(monkeypatch, w, "rr")] == ["дальше"]
    assert w.calls[1][1] is None


def test_unsure_or_repeated_text_stays_out_of_context(monkeypatch):
    w = Whisper(lambda n, prompt: [("хорошо начали", -0.2), ("непонятный шум", -1.0), ("хорошо начали", -0.2),
                                   ("конец", -0.2)][n - 1])
    out = run(monkeypatch, w, "rrrr")
    assert [u["text"] for u in out][1] == "непонятный шум"  # kept in the transcript
    assert w.calls[3][1].strip() == "хорошо начали"
