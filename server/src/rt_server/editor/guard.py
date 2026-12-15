"""Checks of the edits a strong model made (design: docs/design/transcript-editor.md, section 6).

The model returns the full new text of a line. The line is compared with the raw one word by word
and every change is judged on its own: a bad one is undone, the good ones in the same line stay.
Speech recognition errors sound like the words that were said, so a replacement that sounds
different is a translation or an invention."""

from __future__ import annotations

import difflib
import re

MAX_CUT = 6        # words that may vanish in one place (repeats, false starts, fillers)
MAX_GROW = 3       # words a replacement may add
MAX_INSERT = 2     # words that may appear from nowhere (a lost preposition, "[інший спікер?]")
MIN_SOUND = 0.35   # 0..1; see section 6 for how it was chosen
MIN_SOUND_LATIN = 0.6  # an English word written in Cyrillic: only if it was a garbled Slavic word
MARK = "[нерозбірливо]"   # may replace only a place the pipeline listed as unclear (edit_unclear.tsv)

FILLER = re.compile(r"^(?:[еэаммн]+(?:-[еэаммн]+)*|эм|ем|ну|uh|um|hmm|mm|ah|er)$", re.I)
UK_ONLY, RU_ONLY = frozenset("іїєґ"), frozenset("ыэъё")
TR = {**dict(zip("абвгґдеєжзиіїйклмнопрстуфхцчшщьюяыэёъ",
                 ["a", "b", "v", "h", "g", "d", "e", "ie", "zh", "z", "y", "i", "i", "i", "k", "l", "m", "n", "o", "p",
                  "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "sch", "", "iu", "ia", "y", "e", "e", ""]))}


def _letters(t: str) -> str:
    return re.sub(r"[\W_]+", "", t.lower())


def _words(t: str) -> list[str]:
    return [w for w in re.sub(r"[^\w'’-]", " ", t.lower()).split() if not FILLER.match(w)]


def latin_share(t: str) -> float:
    lat = sum(c.isascii() and c.isalpha() for c in t)
    cyr = sum(c.isalpha() and not c.isascii() for c in t)
    return lat / max(lat + cyr, 1)


def sound(a: str, b: str) -> float:
    """How alike two fragments sound, 0..1, whatever alphabet they are in."""
    def key(t: str) -> str:
        t = "".join(TR.get(c, c) for c in _letters(t))
        for x, y in (("ck", "k"), ("ph", "f"), ("g", "h"), ("c", "k"), ("q", "k"), ("w", "v"), ("y", "i"), ("j", "i")):
            t = t.replace(x, y)
        return t
    return difflib.SequenceMatcher(None, key(a), key(b), autojunk=False).ratio()


def _inside(old: str, places) -> bool:
    """`old` is a listed unclear place or a part of one (a word or two around it may come along)."""
    wo = _words(old)
    for p in places:
        wp = _words(p)
        if wo and (" ".join(wo) in " ".join(wp) or (" ".join(wp) in " ".join(wo) and len(wo) <= len(wp) + 2)):
            return True
    return False


def refuse(old: str, new: str, line: str, lang: str = "", places=()) -> str | None:
    """Why this change must not be made (None = fine). `old` may be empty (an insertion), and so may `new`.
    `places`: the unclear fragments of this line, the only text [нерозбірливо] may replace."""
    if MARK in new or MARK in old:
        rest = _words(new.replace(MARK, " "))
        if MARK in old or not _inside(old, places) or len(rest) > MAX_INSERT:
            return "mark"
        return None
    wo, wn = _words(old), _words(new)
    if _letters(old) == _letters(new):
        return None  # punctuation, capitals, word breaks
    if len(wo) - len(wn) > MAX_CUT:
        return "cut"
    if not wn:
        return None
    if len(wn) > (len(wo) + MAX_GROW if wo else MAX_INSERT):
        return "grown"
    if not wo:
        return None
    s = sound(old, new)
    if latin_share(old) > 0.5 > latin_share(new) and s < MIN_SOUND_LATIN:
        return "translated"
    if s < MIN_SOUND:
        return "unlike"
    low = set(line.lower())
    for name, mine, other in (("uk", UK_ONLY, RU_ONLY), ("ru", RU_ONLY, UK_ONLY)):
        if set(new.lower()) & other and (lang == name or low & mine) and not low & other:
            return "language"
    return None


def check(raw: str, new: str, lang: str = "", places=()) -> tuple[str, int, list[str]]:
    """`lang`: the recogniser's label of the line. Returns (text to use, number of changes made, reasons of the changes undone)."""
    a, b = raw.split(), new.split()
    out: list[str] = []
    made, undone = 0, []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            out += a[i1:i2]
        elif why := refuse(" ".join(a[i1:i2]), " ".join(b[j1:j2]), raw, lang, places):
            undone.append(why)
            out += a[i1:i2]
        else:
            made += 1
            out += b[j1:j2]
    return " ".join(out), made, undone
