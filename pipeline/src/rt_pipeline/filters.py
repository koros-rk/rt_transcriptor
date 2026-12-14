"""Hallucination filter for ASR segments (Whisper phantom phrases, noise)."""

from __future__ import annotations

from .config import HALLU_MAX_DUR, LOOP_MIN_WORDS, LOOP_UNIQUE, LOW_LOGPROB

# Phrases Whisper is known to invent on silence/noise (learned from subtitle data).
# Always dropped when they make up a whole segment:
HALLU_ALWAYS = (
    "продолжение следует", "субтитры", "редактор субтитров", "спасибо за просмотр",
    "дякую за перегляд", "дякуємо за перегляд", "субтитри", "thanks for watching",
    "thank you for watching", "please subscribe", "амара.орг", "amara.org",
)
# Dropped only when a short chunk consists of nothing else:
HALLU_SHORT = {
    "thank you", "thank you very much", "thanks", "you", "so", "bye", "amen",
    "mm-hmm", "hmm", "uh", "um", "oh", "okay", "ok", "good luck",
    "спасибо", "дякую", "начнем", "все", "угу",
}


def norm_text(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum() or ch in " -").strip()


def is_loop(text: str) -> bool:
    """One word or phrase repeated over and over (the decoder got stuck)."""
    words = norm_text(text).split()
    return len(words) >= LOOP_MIN_WORDS and len(set(words)) < LOOP_UNIQUE * len(words)


def is_hallucination(seg: dict, chunk_dur: float) -> bool:
    t = norm_text(seg["text"])
    if not t:
        return True
    if any(h in t for h in HALLU_ALWAYS) and len(t) < 60:
        return True
    if seg.get("no_speech_prob", 0) > 0.6 and seg.get("avg_logprob", 0) < -1.0:
        return True
    if chunk_dur < HALLU_MAX_DUR and t.rstrip(" .") in HALLU_SHORT:
        return True
    if chunk_dur < HALLU_MAX_DUR and seg.get("avg_logprob", 0) < LOW_LOGPROB:
        return True
    return False
