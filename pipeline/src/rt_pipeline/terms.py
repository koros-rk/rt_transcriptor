"""Domain terms: names the recogniser wrote as they sound are put back into their right spelling.

The caller passes a UTF-8 file, one term per line, `#` starts a comment:

    Asterisk
    TkPhone = тікейфон, ті кей фон      (how it is said, when the spelling does not tell)

Cyrillic terms and abbreviations are matched only when the line says how they sound.

A window of 1-3 words is replaced by the term it sounds like, but only if at least one of its words
is not an ordinary word of uk / ru / en (`wordfreq`): "tower" stays although it is close to "Docker".
Comparing is done on a rough phonetic key, so и/і/ы, о/а, voiced/unvoiced consonants and case endings
do not matter. Thresholds were chosen on live recordings with 147k words of reference texts as the
check for false replacements (2026-12-14).
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from .config import TERM_EXACT_LEN, TERM_MAX_WORDS, TERM_MIN_KEY, TERM_SAID_KEY, TERM_SIMILARITY

_DIMINUTIVE = re.compile(r"(к|оч?к|ечк)(а|и|у|е|і|ой|ою|ам|ами|ах)$")
_SPELLED = frozenset("ai db id io ip js ui".split())  # parts of CamelCase names said by letters
_WORD = re.compile(r"[\w’'ʼ-]+")
_BREAK = re.compile(r"[.,!?;:…\n]")
_ENDING = re.compile(r"(ами|ями|ові|ом|ем|ів|ов|ах|ям|ях|ам|ою|ой|ей|ої|ий|ый|ный|ний|ні|ии|а|у|і|и|ы|е|ю|я)$")
_LETTERS = dict(zip("abcdefghijklmnopqrstuvwxyz",
                    "ей бі сі ді і еф джі ейч ай джей кей ел ем ен о пі кю ар ес ті ю ві даблю екс вай зет".split()))
# English spelling -> Ukrainian sounds, longer groups first
_SOUNDS = (("tion", "шн"), ("sh", "ш"), ("ch", "ч"), ("ph", "ф"), ("ck", "к"), ("th", "т"), ("oo", "у"),
           ("ee", "і"), ("ea", "і"), ("qu", "кв"), ("x", "кс"), ("j", "дж"), ("w", "в"), ("y", "і"), ("c", "к"),
           ("q", "к"), *zip("abdefghiklmnoprstuvz", "абдефггіклмнопрстувз"))
_KEY = tuple((re.compile(a), b) for a, b in (
    ("дж", "ж"), ("[’'ʼьъ-]", ""), ("[иіїыйj]", "и"), ("[еэєё]", "е"), ("[оа]", "а"), ("ю", "у"), ("я", "а"),
    ("[ґг]", "г"), ("щ", "ш"), ("б", "п"), ("д", "т"), ("з", "с"), ("в", "ф"), (r"(.)\1+", r"\1")))


def say(word: str) -> str:
    """How a Latin word is likely said, in Cyrillic: CamelCase parts, abbreviations by letters."""
    out = ""
    for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[^A-Za-z]+", word):
        low = part.lower()
        if part.isascii() and part.isalpha() and (part.isupper() and len(part) <= 5 or low in _SPELLED
                                                 or not re.search("[aeiouy]", low)):
            out += "".join(_LETTERS[c] for c in low)
            continue
        low = re.sub(r"(?<=[aeiouy][^aeiouy])e$", "", low)  # silent e: phone, pipeline
        for a, b in _SOUNDS:
            low = low.replace(a, b)
        out += low
    return out


def key(text: str) -> str:
    text = text.lower()
    for rx, to in _KEY:
        text = rx.sub(to, text)
    return text


@lru_cache(maxsize=50_000)
def is_ordinary(word: str, strict: bool = False) -> bool:
    """A word people use in uk / ru / en. Short capitals ("PG") are spelled letters, not words.
    strict: only words of the frequency lists, not the ones taken for diminutives of them."""
    from wordfreq import zipf_frequency
    if word.isascii():
        if word.isupper() and 2 <= len(word) <= 4:
            return False
        return len(word) < 2 or zipf_frequency(word, "en") >= 2.0
    known = lambda w: any(zipf_frequency(w, lang) > 0 for lang in ("uk", "ru"))  # noqa: E731
    if known(word):
        return True
    if strict:
        return False
    stem = _DIMINUTIVE.sub("", word.lower())  # "системка" is made from "система", not from "systemd"
    return stem != word.lower() and len(stem) >= 4 and any(known(stem + e) for e in ("", "а", "я"))


def _plain(text: str) -> str:
    return re.sub(r"[\s-]+", "", text.lower())


def _words(text: str) -> list[str]:
    return _WORD.findall(text)


def read_terms(path: Path) -> dict[str, list[str]]:
    """term -> ways it is said (empty list: worked out from the spelling)."""
    terms: dict[str, list[str]] = {}
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = re.sub(r"(^|\s)#.*", "", line)  # "C#" is a term, " # text" is a comment
        term, _, said = line.partition("=")
        if term.strip():
            terms.setdefault(term.strip(), []).extend(s.strip() for s in said.split(",") if s.strip())
    return terms


class TermFixer:
    def __init__(self, terms: dict[str, list[str]]):
        self.keys: list[tuple[str, str]] = []
        seen = set()
        for term, said in terms.items():
            words = _words(term)
            # Not matched by sound unless the caller says how they sound: Cyrillic terms (mostly plain
            # words, the match would undo their case endings) and abbreviations (TCP is close to TTP).
            # They still go to the final editor.
            if not said and (not term.isascii() or term.isupper()):
                continue
            for s in said or ["".join(words)]:
                k = key("".join(say(w) for w in _words(s)) if said else "".join(say(w) for w in words))
                if len(k) >= TERM_MIN_KEY and (term, k) not in seen:
                    seen.add((term, k))
                    self.keys.append((term, k))
        # how the caller said a term sounds: an exact match of these is taken also for a short word and for
        # one that only looks like a diminutive of a real word
        self.said: dict[str, str] = {}
        for term, said in terms.items():
            for s in said:
                for k in {key(s), key(_ENDING.sub("", s))}:
                    if len(k) >= TERM_SAID_KEY:
                        self.said.setdefault(k, term)
        self.spelled = {_plain(t) for t in terms}
        self.cyrillic = {key(_ENDING.sub("", _plain(t))) for t in terms if not t.isascii()}
        self._best = lru_cache(maxsize=100_000)(self._best_uncached)

    def _best_uncached(self, sound: str) -> tuple[float, str | None]:
        from rapidfuzz.distance import Levenshtein
        best: tuple[float, str | None] = (0.0, None)
        for k in {key(sound), key(_ENDING.sub("", sound))}:
            if len(k) < TERM_MIN_KEY:
                continue
            for term, tk in self.keys:
                v = Levenshtein.normalized_similarity(k, tk, score_cutoff=TERM_SIMILARITY)
                if v > best[0] and (len(tk) > TERM_EXACT_LEN or v == 1):
                    best = (v, term)
        return best

    def _match(self, text: str, w: list[re.Match], i: int, n: int) -> tuple[float, str | None]:
        if i + n > len(w) or any(_BREAK.search(text, w[j].end(), w[j + 1].start()) for j in range(i, i + n - 1)):
            return 0.0, None
        words = [m[0] for m in w[i:i + n]]
        if any(len(x) < 2 for x in words) or all(is_ordinary(x, strict=True) for x in words):
            return 0.0, None
        sound = "".join(say(x) for x in words)
        for k in (key(sound), key(_ENDING.sub("", sound))):
            if k in self.said:
                return 1.0, self.said[k]
        if all(is_ordinary(x) for x in words):
            return 0.0, None
        return self._best(sound)

    def _right_already(self, fragment: str, term: str) -> bool:
        """The term itself, another term of the list, or a Cyrillic term with a case ending."""
        f = _plain(fragment)
        return f in self.spelled or _plain(term) in f or key(_ENDING.sub("", f)) in self.cyrillic

    def fix(self, text: str) -> tuple[str, list[tuple[str, str]]]:
        """-> (text, [(fragment, term), ...])"""
        if not self.keys:
            return text, []
        w = list(_WORD.finditer(text))
        out, pos, i, done = [], 0, 0, []
        while i < len(w):
            n, best = 1, self._match(text, w, i, 1)
            for m in range(2, TERM_MAX_WORDS + 1):
                c = self._match(text, w, i, m)
                if c[0] > best[0] + 0.05:  # a longer window must be clearly better, or it eats a neighbour
                    n, best = m, c
            inner = (self._match(text, w, i + d, m)[0] for d in range(1, n) for m in range(1, n - d + 1))
            if best[1] is None or any(v >= best[0] for v in inner):
                i += 1
                continue
            a, b = w[i].start(), w[i + n - 1].end()
            if not self._right_already(text[a:b], best[1]):
                out += [text[pos:a], best[1]]
                pos = b
                done.append((text[a:b], best[1]))
            i += n
        return "".join(out) + text[pos:], done


def _fix_word_list(words: list[list], done: list[tuple[str, str]]) -> None:
    """The same replacements in the [word, p, model] list, so confidence keeps describing the text."""
    start = 0
    for fragment, term in done:
        parts = _words(fragment)
        for i in range(start, len(words) - len(parts) + 1):
            run = words[i:i + len(parts)]
            if [p for r in run for p in _words(r[0])] == parts:
                tail = re.search(r"[^\w’'ʼ-]*$", run[-1][0])[0]
                words[i:i + len(parts)] = [[term + tail, min(r[1] for r in run), run[0][2]]]
                start = i + 1
                break


def apply_terms(utts: list[dict], terms: dict[str, list[str]]) -> list[dict]:
    """Fix the utterances in place. -> [{"i", "from", "to"}, ...] for terms_applied.json"""
    fixer, log = TermFixer(terms), []
    for i, u in enumerate(utts):
        u["text"], done = fixer.fix(u["text"])
        if done:
            _fix_word_list(u.get("_words", []), done)
            log += [{"i": i, "from": a, "to": b} for a, b in done]
    return log
