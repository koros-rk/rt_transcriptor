"""Model-head finishing mode: post-edit a transcript with a LOCAL LLM.

  rt-local-edit <transcript_dir> [--model qwen3.5-9b]

Reads <dir>/transcript.json, asks the model for find->replace fixes with
prompts/correct_local.md, checks every pair with a guard, writes <dir>/edits_local.json and
<dir>/edits_local_pairs.json (every pair with its verdict), applies the edits (raw ASR is kept
in transcript_raw.json) and writes <dir>/local_edit_log.json.

Design (QA 2026-12-05, proposals P1-P5):
  P1 output = JSONL {"i": N, "fix": [["old", "new"], ...]} / {"i": N, "drop": true}: the model
     never re-types a line, so it cannot translate or paraphrase it;
  P2 every pair passes guard_pair(): short fragments, no alphabet/language switch, no
     translation, no reorder, sound-alike replacements only, no ending-only changes;
  P3 a pair whose "old" is not in line i but in exactly one other line of the chunk is
     re-targeted there (index drift), otherwise dropped;
  P4 rules before AND a reminder after the transcript; no language column; long lines are
     shown as sentence rows i.1, i.2 ...;
  P5 streaming generation stopped on 3 identical lines (greedy loops), pair de-duplication,
     tolerant JSON parsing.
Measured (19 eval samples, ~55 min of speech): Qwen3.5 9B 13.1 -> 12.8 % WER-tol in ~5 min,
~21 tok/s, 6.1 GB peak; safe but a small gain (Claude post-edit: 8.2 %).
The model runtime comes from the platform (mac: mlx-lm; Linux / Windows: llama.cpp llama-server).
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import time
from pathlib import Path

from .config import PROMPTS
from .edits import apply_edits
from .platforms import get_platform

PROMPT = PROMPTS / "correct_local.md"

REMINDER = ("\n---\nEnd of transcript. Now output the fixes as JSON lines "
            '{"i": N, "fix": [["exact wrong fragment", "replacement"]]}. Same language and '
            "alphabet as the original, never translate, never change grammar. "
            "Output nothing if no line needs a fix.")


# ---------------------------------------------------------------- input rows / output parsing
def chunks(utts: list[dict], max_words: int) -> list[list[int]]:
    res, cur, n = [], [], 0
    for i, u in enumerate(utts):
        w = len(u["text"].split())
        if cur and n + w > max_words:
            res.append(cur)
            cur, n = [], 0
        cur.append(i)
        n += w
    if cur:
        res.append(cur)
    return res


def rows_for(utts, ch, split: int) -> str:
    """One row per utterance; utterances longer than `split` words are shown as rows i.1, i.2 ...
    cut at sentence ends. Fixes name the utterance by its integer part."""
    out = []
    for i in ch:
        t = utts[i]["text"]
        if split and len(t.split()) > split:
            parts, cur = [], ""
            for x in re.split(r"(?<=[.!?])\s+", t):
                if cur and len((cur + " " + x).split()) > split:
                    parts.append(cur)
                    cur = x
                else:
                    cur = (cur + " " + x).strip()
            parts.append(cur)
            out += [f"{i}.{k + 1}\t{utts[i]['speaker']}\t{p}" for k, p in enumerate(parts)]
        else:
            out.append(f"{i}\t{utts[i]['speaker']}\t{t}")
    return "\n".join(out)


def parse_objs(raw: str) -> list[dict] | None:
    """JSONL or a JSON array; tolerant to fences, prose and a truncated tail."""
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    objs, bad = [], 0
    for m in re.finditer(r"\{[^{}]*?\"i\"\s*:\s*\"?\d+(?:\.\d+)?\"?.*?\}(?=\s*(?:,|\]|\n|$))", raw, re.S):
        s = re.sub(r",\s*([\]}])", r"\1", m.group(0))
        o = None
        for cand in (s, s[:-1] + "]" * (s.count("[") - s.count("]")) + "}"):  # [["a","b"]} -> [["a","b"]]}
            try:
                o = json.loads(cand)
                break
            except json.JSONDecodeError:
                continue
        if o is None:
            bad += 1
            continue
        if isinstance(o, dict) and re.fullmatch(r"\d+(\.\d+)?", str(o.get("i", ""))):
            o["i"] = int(float(str(o["i"]).split(".")[0]))
            objs.append(o)
    if not objs and bad:
        return None
    return objs


# ---------------------------------------------------------------- guard
FILLER = re.compile(r"^(?:[еэаммн]+(?:-[еэаммн]+)*|эм|ем|ну|uh|um|hmm|mm|ah|er)[,.]?$", re.I)
UK_ONLY, RU_ONLY = set("іїєґ"), set("ыэъё")
TR = dict(zip("абвгґдеєжзиіїйклмнопрстуфхцчшщьюяыэёъ",
              ["a", "b", "v", "h", "g", "d", "e", "ie", "zh", "z", "y", "i", "i", "i", "k", "l", "m", "n",
               "o", "p", "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "sch", "", "iu", "ia", "y", "e",
               "e", ""]))


def latin_share(t: str) -> float:
    lat = sum(c.isascii() and c.isalpha() for c in t)
    cyr = sum(c.isalpha() and not c.isascii() for c in t)
    return lat / max(lat + cyr, 1)


def inflection_only(a: str, b: str) -> bool:
    """True if every changed word only changes its ending (графа->графи, інстанс->інстансів)."""
    wa, wb = a.lower().split(), b.lower().split()
    if len(wa) != len(wb) or wa == wb:
        return False
    for x, y in zip(wa, wb):
        x, y = x.strip(".,!?;:«»\"'"), y.strip(".,!?;:«»\"'")
        if x == y:
            continue
        k = 0
        while k < min(len(x), len(y)) and x[k] == y[k]:
            k += 1
        if k < 4 or max(len(x), len(y)) - k > 3:
            return False
    return True


def translit(t: str) -> str:
    """Crude Cyrillic->Latin so 'сетапс' ~ 'setups' and 'кубернетіс' ~ 'kubernetes'."""
    t = "".join(TR.get(c, c) for c in t.lower()).replace("g", "h")  # uk г / ru г / en g collide
    return re.sub(r"[^a-z0-9 ]", "", t)


def sound_sim(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, translit(a), translit(b), autojunk=False).ratio()


def n_latin_words(t: str) -> int:
    return sum(1 for w in t.split() if latin_share(w) > 0.5)


def uk_ru_switch(old: str, new: str, line: str) -> bool:
    """New fragment brings letters of the other East-Slavic language than the line uses."""
    lo, no, ll = old.lower(), new.lower(), line.lower()
    uk_line = sum(c in UK_ONLY for c in ll) > sum(c in RU_ONLY for c in ll)
    ru_line = sum(c in RU_ONLY for c in ll) > sum(c in UK_ONLY for c in ll)
    adds_uk = sum(c in UK_ONLY for c in no) > sum(c in UK_ONLY for c in lo)
    adds_ru = sum(c in RU_ONLY for c in no) > sum(c in RU_ONLY for c in lo)
    drops_ru = latin_share(new) < 0.5 and sum(c in RU_ONLY for c in no) < sum(c in RU_ONLY for c in lo)
    drops_uk = latin_share(new) < 0.5 and sum(c in UK_ONLY for c in no) < sum(c in UK_ONLY for c in lo)
    return (adds_uk and (ru_line or not uk_line and any(c in RU_ONLY for c in lo))) or \
           (adds_ru and (uk_line or not ru_line and any(c in UK_ONLY for c in lo))) or \
           (drops_ru and ru_line) or (drops_uk and uk_line)


def script_flip_unlike(old: str, new: str, min_sim: float = 0.5) -> bool:
    """A word that changes alphabet must sound like the original ('дегрис'->'degrees' ok,
    'для'->'for' = translation)."""
    wo, wn = old.split(), new.split()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, wo, wn, autojunk=False).get_opcodes():
        if tag == "replace":
            a, b = " ".join(wo[i1:i2]), " ".join(wn[j1:j2])
            if (latin_share(a) > 0.5) != (latin_share(b) > 0.5) and sound_sim(a, b) < min_sim:
                return True
    return False


def _w(t: str) -> list[str]:
    return re.sub(r"[^\w\s'-]", " ", t.lower()).split()


def is_deletion_only(old: str, new: str) -> bool:
    """new's words are old's words in the same order with some removed (punctuation ignored)."""
    wo, wn = _w(old), _w(new)
    if not wn or len(wn) >= len(wo):
        return False
    it = iter(wo)
    return all(any(x == y for y in it) for x in wn)


def guard_pair(old: str, new: str, line: str, opts) -> str | None:
    """None = accept, else the reason for rejection."""
    wo, wn = old.split(), new.split()
    if not old.strip() or old == new:
        return "empty/no-op"
    if old not in line:
        return "not-in-line"
    if is_deletion_only(old, new):  # only removes words: repeats, false starts, fillers
        return None if len(wo) <= 15 and len(wo) - len(wn) <= 6 else "delete-too-long"
    if len(wo) > opts.max_old_words:
        return "old-too-long"
    if not new.strip():  # deletion: fillers / stutters / short false starts only
        return None if len(wo) <= 3 or all(FILLER.match(w) for w in wo) else "delete-too-long"
    if len(wn) > len(wo) + 2:
        return "new-too-long"
    lo, ln = latin_share(old), latin_share(new)
    if lo > 0.5 and ln < 0.5:
        return "latin->cyrillic (translation)"
    if lo < 0.5 and ln > 0.5 and len(wo) > 2:
        return "cyrillic->latin phrase (translation)"
    if sorted(old.lower().split()) == sorted(new.lower().split()):
        return "reorder"
    if uk_ru_switch(old, new, line):
        return "uk<->ru switch (translation)"
    if script_flip_unlike(old, new):
        return "alphabet change that sounds different (translation)"
    if n_latin_words(new) < n_latin_words(old):
        return "fewer English words (translation)"
    if opts.min_sim and sound_sim(old, new) < opts.min_sim:
        return f"sounds different (<{opts.min_sim})"
    if opts.no_inflection and inflection_only(old, new):
        return "inflection-only"
    return None


def apply_pairs(utts, ch, objs, opts):
    texts = {i: utts[i]["text"] for i in ch}
    log, seen = [], set()
    for o in objs:
        i = int(o["i"])
        if o.get("drop"):
            ok = i in texts and len(utts[i]["text"].split()) <= 3
            log.append({"i": i, "drop": True, "ok": ok})
            if ok:
                texts[i] = ""
            continue
        for pr in o.get("fix") or []:
            if not (isinstance(pr, list) and len(pr) == 2 and all(isinstance(x, str) for x in pr)):
                continue
            old, new = pr
            if (i, old, new) in seen:
                continue
            seen.add((i, old, new))
            tgt = i
            if i not in texts or old not in texts[i]:
                hits = [k for k in ch if old and old in texts[k]]
                tgt = hits[0] if len(hits) == 1 else None
            reason = "not-in-chunk" if tgt is None else guard_pair(old, new, texts[tgt], opts)
            log.append({"i": i, "to": tgt, "old": old, "new": new, "reject": reason})
            if reason is None:
                t = texts[tgt].replace(old, new, 1)
                texts[tgt] = re.sub(r"\s{2,}", " ", re.sub(r"\s+([,.!?])", r"\1", t)).strip(" ,")
    # apply_edits.py indexes by the RAW transcript: an already edited transcript.json has
    # fewer lines, its position i is not the raw index (orig_i is)
    edits = [{"i": utts[i].get("orig_i", i), "text": t} for i, t in texts.items() if t != utts[i]["text"]]
    return edits, log


# ---------------------------------------------------------------- model
def edit_transcript(d: Path, opts) -> dict:
    plat = get_platform()
    t0 = time.time()
    llm = plat.load_llm(opts.model)
    t_load = time.time() - t0
    rules = PROMPT.read_text(encoding="utf-8")

    def ask(lines: str) -> tuple[str, int]:
        prompt = llm.chat_prompt(rules + "\n\n---\nTRANSCRIPT:\n" + lines + REMINDER)
        out, n = "", 0
        for piece in llm.stream(prompt, opts.max_tokens):
            out += piece
            n += 1
            if piece.endswith("\n"):  # greedy loops: stop when a line repeats 3x
                ls = [x for x in out.splitlines() if x.strip()]
                if len(ls) >= 3 and ls[-1] == ls[-2] == ls[-3]:
                    break
        return out, n

    utts = json.loads((d / "transcript.json").read_text(encoding="utf-8"))["utterances"]
    edits, plog, fails, toks, t1 = [], [], 0, 0, time.time()
    for ch in chunks(utts, opts.chunk_words):
        raw, n = ask(rows_for(utts, ch, opts.split_words))
        toks += n
        objs = parse_objs(raw)
        if objs is None:
            fails += 1
            plog.append({"chunk": ch[0], "unparsed": raw[:2000]})
            continue
        e, lg = apply_pairs(utts, ch, objs, opts)
        edits += e
        plog += lg
    dt = time.time() - t1
    (d / "edits_local.json").write_text(json.dumps(edits, ensure_ascii=False, indent=1), encoding="utf-8")
    (d / "edits_local_pairs.json").write_text(json.dumps(plog, ensure_ascii=False, indent=1), encoding="utf-8")
    apply_edits(d, d / "edits_local.json")
    return {"model": llm.repo, "load_s": round(t_load, 1), "edit_s": round(dt, 1), "out_tokens": toks,
            "edited_lines": len(edits), "pairs": sum(1 for x in plog if "old" in x),
            "rejected": sum(1 for x in plog if x.get("reject")), "parse_fail_chunks": fails,
            "peak_gb": llm.peak_memory_gb()}


def main(argv: list[str] | None = None) -> None:
    plat = get_platform()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path, help="transcript folder (with transcript.json)")
    ap.add_argument("--model", default=plat.default_llm,
                    help="alias or HF repo: " + ", ".join(plat.llm_aliases or ["(platform has none)"]))
    ap.add_argument("--chunk-words", type=int, default=600)
    ap.add_argument("--split-words", type=int, default=60, help="show long lines as sentence rows (0=off)")
    ap.add_argument("--max-old-words", type=int, default=5)
    ap.add_argument("--min-sim", type=float, default=0.5, help="min sound similarity old~new (0=off)")
    ap.add_argument("--allow-inflection", dest="no_inflection", action="store_false",
                    help="accept ending-only changes (rejected by default)")
    ap.add_argument("--max-tokens", type=int, default=1200)
    a = ap.parse_args(argv)
    known = {*plat.llm_aliases, *plat.llm_aliases.values()}
    if a.model not in known and not Path(a.model).expanduser().is_dir() and os.environ.get("RT_ALLOW_UNPINNED") != "1":
        ap.error(f"--model {a.model!r} is not a known/pinned model ({', '.join(plat.llm_aliases) or 'none'}); "
                 "set RT_ALLOW_UNPINNED=1 to allow arbitrary Hugging Face repos")
    d = a.dir.expanduser().resolve()
    stats = edit_transcript(d, a)
    (d / "local_edit_log.json").write_text(json.dumps(stats, indent=1), encoding="utf-8")
    print(json.dumps(stats), file=sys.stderr)


if __name__ == "__main__":
    main()
