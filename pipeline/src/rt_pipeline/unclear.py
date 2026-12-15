"""Places the recogniser most likely got wrong, for the final editor (edit_unclear.tsv).

A place is a run of words of one line where at least UNCLEAR_MIN_LOW of UNCLEAR_WINDOW neighbouring words
have a confidence below UNCLEAR_P of their model. The pipeline only points at them: the editor either
restores the words from the context or replaces them with "[нерозбірливо]". Even the best of these
signals is wrong about a third of the time (2026-12-15, test set), so the text itself is never cut here.
"""

from __future__ import annotations

from .config import UNCLEAR_MIN_LOW, UNCLEAR_P, UNCLEAR_WINDOW


def spans(words: list) -> list[tuple[int, int]]:
    """[start, end) word ranges of one line; words = [[word, p, model], ...]."""
    low = [p < UNCLEAR_P.get(m, 0.0) for _, p, m in words]
    n, out = len(words), []
    if n and n < UNCLEAR_WINDOW:  # a short line: all of it or nothing
        return [(0, n)] if sum(low) >= min(UNCLEAR_MIN_LOW, n) and sum(low) * 2 > n else []
    for a in range(n - UNCLEAR_WINDOW + 1):
        if sum(low[a:a + UNCLEAR_WINDOW]) >= UNCLEAR_MIN_LOW:
            idx = [k for k in range(a, a + UNCLEAR_WINDOW) if low[k]]
            s, e = idx[0], idx[-1] + 1
            if out and s <= out[-1][1]:
                out[-1] = (out[-1][0], max(e, out[-1][1]))
            else:
                out.append((s, e))
    return out


def rows(utterances: list[dict]) -> list[str]:
    """`index<TAB>fragment` per place; utterances of word_confidence.json."""
    out = []
    for u in utterances:
        for s, e in spans(u["words"]):
            out.append(f"{u['i']}\t" + " ".join(w for w, _, _ in u["words"][s:e]))
    return out
