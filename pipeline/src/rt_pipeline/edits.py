"""Apply post-edits (agent or local model) to a transcript and re-render md/txt/srt/json.

  rt-apply-edits <transcript_dir> <edits.json>

edits.json: [{"i": <raw utterance index>, "text": "<new text or empty>", "lang"?: "uk|ru|en"}]
(the output format of prompts/correct.md). Several edit files can be applied one after
another (e.g. one per chunk of a long recording); indices always refer to the ORIGINAL ASR
transcript, kept as transcript_raw.json on the first run.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .outputs import write_outputs

# frequent words without distinctive letters ("Дякую, добре" vs "Спасибо, хорошо")
UK_WORDS = {"дякую", "добре", "розумію", "ласка", "що", "це", "як", "але", "чи", "та", "або", "зараз", "тому"}
RU_WORDS = {"спасибо", "хорошо", "понимаю", "пожалуйста", "что", "это", "как", "но", "или", "сейчас", "поэтому"}


class EditError(ValueError):
    pass


def apply_edits(d: Path, edits: Path | list[dict]) -> dict:
    """Apply edits to the transcript in folder d. Returns a small summary."""
    raw_p, cur_p = d / "transcript_raw.json", d / "transcript.json"
    if not cur_p.is_file():
        raise EditError(f"no transcript.json in {d}")
    if isinstance(edits, (str, Path)):
        try:
            edits = json.loads(Path(edits).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise EditError(f"cannot read edits {edits}: {e}") from e
    if not isinstance(edits, list) or not all(isinstance(e, dict) for e in edits):
        raise EditError('edits must be a JSON array of objects {"i": N, "text": "..."}')
    cur = json.loads(cur_p.read_text(encoding="utf-8"))
    # transcript.json without "edited" is a fresh ASR output (first post-edit, or the pipeline
    # was re-run, e.g. the hint pass): it becomes the new raw. Otherwise a stale
    # transcript_raw.json from an earlier ASR run would silently receive the edits.
    if not cur.get("edited"):
        if raw_p.exists() and raw_p.read_text(encoding="utf-8") != cur_p.read_text(encoding="utf-8"):
            raw_p.replace(d / "transcript_raw.prev.json")
            print("note: transcript.json is a new ASR run; old transcript_raw.json -> transcript_raw.prev.json",
                  file=sys.stderr)
        raw_p.write_text(cur_p.read_text(encoding="utf-8"), encoding="utf-8")
    elif not raw_p.exists():
        raise EditError(f"{cur_p} is already edited but {raw_p.name} is missing: cannot map indices")
    raw = json.loads(raw_p.read_text(encoding="utf-8"))
    # current texts by original index (edits from earlier files are kept)
    texts = {u.get("orig_i", i): u["text"] for i, u in enumerate(cur["utterances"])}
    langs = {u.get("orig_i", i): u["lang"] for i, u in enumerate(cur["utterances"])}
    n_raw = len(raw["utterances"])
    bad = [e.get("i") for e in edits if not str(e.get("i", "")).isdigit() or int(e["i"]) >= n_raw]
    if bad:  # an index the raw transcript does not have means the edits target another version
        raise EditError(f"edits reference indices not in {raw_p.name} (0..{n_raw - 1}): {bad[:10]}; nothing applied")
    for e in edits:
        i = int(e["i"])
        if "text" in e:  # {"i": N, "lang": "uk"} without "text" only relabels, it must not delete
            texts[i] = (e.get("text") or "").strip()
        elif i not in texts:
            continue
        if e.get("lang"):
            langs[i] = e["lang"]
        elif texts[i] and "+" not in langs.get(i, "+"):
            # ASR label can be stale after an edit (ru label on restored Ukrainian text):
            # relabel single-language lines by alphabet when Cyrillic letters say so
            low = texts[i].lower()
            words = set(low.replace(",", " ").replace(".", " ").replace("?", " ").split())
            uk_l = sum(c in "іїєґ" for c in low) + len(words & UK_WORDS)
            ru_l = sum(c in "ыэъё" for c in low) + len(words & RU_WORDS)
            guess = "uk" if uk_l and not ru_l else "ru" if ru_l and not uk_l else None
            if guess and guess != langs[i] and langs[i] in ("uk", "ru"):
                langs[i] = guess
    utts = []
    for i, u in enumerate(raw["utterances"]):
        t = texts.get(i, "")
        if t:
            utts.append({**u, "text": t, "lang": langs.get(i, u["lang"]), "orig_i": i})
    meta = {k: v for k, v in raw.items() if k not in ("utterances", "source")}
    meta["edited"] = True
    write_outputs(utts, d, Path(raw.get("source", "audio")), meta)
    return {"applied": len(edits), "raw_utterances": n_raw, "utterances": len(utts)}


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        sys.exit(__doc__)
    d = Path(argv[0]).expanduser().resolve()
    try:
        s = apply_edits(d, Path(argv[1]))
    except EditError as e:
        sys.exit(str(e))
    print(f"{s['applied']} edits applied, {s['raw_utterances']} -> {s['utterances']} utterances: {d / 'transcript.md'}")


if __name__ == "__main__":
    main()
