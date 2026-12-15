"""Per-turn language choice: Whisper language-ID + per-speaker priors."""

from __future__ import annotations

from .config import CONFIDENT_LID, DOMINANT_PRIOR, SHORT_CHUNK, SURZHYK_PRIOR, SWITCH_LID


def script_lang(text: str, allowed: list[str]) -> str:
    """Language label from the alphabet, for backends without language-ID."""
    t = text.lower()
    lat = sum(c.isascii() and c.isalpha() for c in t)
    cyr = sum("а" <= c <= "я" or c in "іїєґёыэъ" for c in t)
    if lat > cyr and "en" in allowed:
        return "en"
    uk = sum(c in "іїєґ'’" for c in t)
    ru = sum(c in "ыэъё" for c in t)
    if "uk" in allowed and (uk >= ru or "ru" not in allowed):
        return "uk"
    return "ru" if "ru" in allowed else allowed[0]


def speaker_priors(items: list[dict], allowed: list[str]) -> dict[str, dict[str, float]]:
    """Per speaker: duration-weighted language distribution from long chunks."""
    acc: dict[str, dict[str, float]] = {}
    for it in items:
        if it["dur"] < SHORT_CHUNK:
            continue
        d = acc.setdefault(it["speaker"], {l: 0.0 for l in allowed})
        for l, p in it["probs"].items():
            d[l] += p * it["dur"]
    pri = {}
    for spk, d in acc.items():
        tot = sum(d.values()) or 1.0
        # smoothing so a speaker's rare language can still win on strong evidence
        pri[spk] = {l: (v / tot) * 0.9 + 0.1 / len(allowed) for l, v in d.items()}
    return pri


def pick_lang(it: dict, pri: dict[str, dict[str, float]]) -> str:
    probs = it["probs"]
    best = max(probs, key=probs.get)
    if it["speaker"] not in pri:
        return best
    prior = pri[it["speaker"]]
    dom = max(prior, key=prior.get)
    short = it["dur"] < SHORT_CHUNK
    need = SWITCH_LID if (short and best != dom and prior[dom] >= DOMINANT_PRIOR) else CONFIDENT_LID
    if probs[best] >= need:
        return best
    if need == SWITCH_LID:  # short turn of a speaker with a clear main language: stay in it
        return dom
    # Whisper LID leans to Russian on Ukrainian speech ("Окей, добре" -> ru 0.83; even
    # 8 s Ukrainian turns can come out ru ~0.7), so the speaker's usual language weighs in:
    # squared for short chunks, linearly for long ones.
    power = 2 if short else 1
    return max(probs, key=lambda l: probs[l] * prior[l] ** power)


def maybe_surzhyk(it: dict, pri: dict[str, dict[str, float]]) -> bool:
    """A turn taken for Russian whose speaker also speaks Ukrainian: Whisper's language-ID gives
    Russian >= 0.9 for surzhyk, so no threshold helps and the words have to decide (words.py)."""
    return it["lng"] == "ru" and pri.get(it["speaker"], {}).get("uk", 0.0) >= SURZHYK_PRIOR
