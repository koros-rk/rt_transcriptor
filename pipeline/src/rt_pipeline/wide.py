"""Short turns heard together with the speech around them.

A turn of a second or two gives Parakeet nothing to go by, and it writes fluent nonsense. Such a turn
is recognised once more with up to WIDE_SIDE seconds of its neighbours on both sides; only the words
that fall into the turn itself are kept. The neighbours' own texts do not change.

Only neighbours of the same language are used: across languages the model stays in one of them and
loses or garbles the other.
"""

from __future__ import annotations

from .config import SR, WIDE_GAP, WIDE_KEEP, WIDE_MIN_WORDS, WIDE_SIDE, WIDE_TURN
from .filters import norm_text


def windows(items: list[dict], langs) -> list[dict]:
    """-> [{"i": item index, "start", "end", "near": indices of the turns inside}] for the short turns
    of `langs` that have such a neighbour. `items` are in time order, with start / end / lng."""
    out = []
    for i, it in enumerate(items):
        if it["end"] - it["start"] >= WIDE_TURN or it["lng"] not in langs:
            continue
        lo, hi, near = it["start"], it["end"], [i]
        j = i - 1
        while j >= 0 and items[j]["lng"] == it["lng"] and lo - items[j]["end"] <= WIDE_GAP and it["start"] - lo < WIDE_SIDE:
            lo = min(lo, max(items[j]["start"], it["start"] - WIDE_SIDE))
            near.append(j)
            j -= 1
        j = i + 1
        while j < len(items) and items[j]["lng"] == it["lng"] and items[j]["start"] - hi <= WIDE_GAP and hi - it["end"] < WIDE_SIDE:
            hi = max(hi, min(items[j]["end"], it["end"] + WIDE_SIDE))
            near.append(j)
            j += 1
        if len(near) > 1:
            out.append({"i": i, "start": lo, "end": hi, "near": near})
    return out


def cut(audio, win: dict, pad_s: float):
    return audio[max(0, int((win["start"] - pad_s) * SR)): int((win["end"] + pad_s) * SR)]


def own_words(win: dict, items: list[dict], timed: list, pad_s: float) -> list[int]:
    """Indices of the words of the window that belong to its turn. `timed`: start of every word, seconds
    from the beginning of the cut audio. A word in a pause goes to the nearest turn."""
    t0 = max(0.0, win["start"] - pad_s)

    def owner(t: float) -> int:
        return min(win["near"], key=lambda k: max(items[k]["start"] - t, t - items[k]["end"], 0.0))
    return [n for n, t in enumerate(timed) if owner(t0 + t) == win["i"]]


def choose(draft: dict, wide: dict) -> dict:
    """The wide result, unless it lost the words of the turn (then the separately made draft)."""
    a, b = norm_text(draft["text"]).split(), norm_text(wide["text"]).split()
    if not b or (len(a) >= WIDE_MIN_WORDS and len(b) < WIDE_KEEP * len(a)):
        return draft
    return wide
