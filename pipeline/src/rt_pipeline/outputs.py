"""Transcript files (md / txt / srt / json) and the headless edit request."""

from __future__ import annotations

import json
from pathlib import Path

from .config import PROMPTS
from .confidence import LOW_CONF
from .unclear import rows as unclear_rows
from .util import ts


def write_word_confidence(out_dir: Path, utts: list[dict]) -> None:
    """word_confidence.json: words of each RAW utterance (same index as transcript.json /
    edit_input.tsv) with the ASR model's probability. Takes the private "_words" key off the
    utterances, so the transcript files stay exactly as without confidence."""
    rows = [{"i": i, "speaker": u["speaker"], "words": u.pop("_words", [])} for i, u in enumerate(utts)]
    if not any(r["words"] for r in rows):
        return  # backend without confidence (or disabled): no file
    doc = {
        "about": "Per-word ASR confidence of the raw transcript (transcript_raw.json once edited). "
                 "words: [word, p, model]; p = mean token probability 0..1 from that model, not "
                 "comparable across models; low = p below low_threshold[model]. Agent edits do not "
                 "update this file.",
        "low_threshold": LOW_CONF,
        "utterances": rows,
    }
    (out_dir / "word_confidence.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def low_confidence_rows(out_dir: Path) -> list[str]:
    """`index<TAB>word(p) word(p) ...` for raw lines with low-confidence words (empty if no file)."""
    f = out_dir / "word_confidence.json"
    if not f.exists():
        return []
    doc = json.loads(f.read_text(encoding="utf-8"))
    th = doc.get("low_threshold", LOW_CONF)
    rows = []
    for u in doc["utterances"]:
        low = [f"{w}({p:.2f})" for w, p, m in u["words"] if p < th.get(m, 0.5)]
        if low:
            rows.append(f"{u['i']}\t" + " ".join(low))
    return rows


def write_outputs(utts: list[dict], out_dir: Path, src: Path, meta: dict) -> None:
    # meta["diarized"] is False for --no-diarize: one pseudo-speaker, so the readable files carry no
    # "Спікер 1:" on every line (transcript.json keeps the speaker field for tools). Older
    # transcript.json files have no key: they were diarized.
    who = meta.get("diarized", True)
    spk = (lambda u: f"{u['speaker']}: ") if who else (lambda u: "")
    info = f"спікерів: {meta['speakers']}" if who else "без розділення на спікерів"
    md = [f"# Транскрипція: {src.name}", "",
          f"_Модель: {meta['asr_model']} · мова: {meta['lang']} · {info}_", ""]
    if who:
        md += [f"**[{ts(u['start'])}] {u['speaker']}** `{u['lang']}`: {u['text']}\n" for u in utts]
    else:
        md += [f"**[{ts(u['start'])}]** `{u['lang']}`: {u['text']}\n" for u in utts]
    (out_dir / "transcript.md").write_text("\n".join(md), encoding="utf-8")

    (out_dir / "transcript.txt").write_text(
        "\n".join(f"[{ts(u['start'])}] {spk(u)}{u['text']}" for u in utts) + "\n", encoding="utf-8")

    srt = [f"{i}\n{ts(u['start'], True)} --> {ts(u['end'], True)}\n{spk(u)}{u['text']}\n"
           for i, u in enumerate(utts, 1)]
    (out_dir / "transcript.srt").write_text("\n".join(srt), encoding="utf-8")

    (out_dir / "transcript.json").write_text(
        json.dumps({"source": str(src), **meta, "utterances": utts}, ensure_ascii=False, indent=2),
        encoding="utf-8")


def write_edit_request(out_dir: Path, edited_by: str | None, terms: dict[str, list[str]] | None = None) -> None:
    """Headless hand-off for a final agent: current lines indexed by the RAW utterance index,
    the readable-transcript rules and how to apply the agent's edits."""
    tr = json.loads((out_dir / "transcript.json").read_text(encoding="utf-8"))
    rows = [f"{u.get('orig_i', i)}\t{u['speaker']}\t{u['lang']}\t{u['text']}"
            for i, u in enumerate(tr["utterances"])]
    (out_dir / "edit_input.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    (out_dir / "edit_rules.md").write_text((PROMPTS / "correct.md").read_text(encoding="utf-8"), encoding="utf-8")
    req = {
        "task": "post-edit the ASR transcript into a readable transcript",
        "state": f"already post-edited by local model {edited_by}" if edited_by else "raw ASR",
        "rules": "edit_rules.md",
        "input": "edit_input.tsv  (index<TAB>speaker<TAB>lang<TAB>text; index = raw utterance index)",
        "output": 'JSON array of changed lines only: [{"i": N, "text": "...", "lang": "uk|ru|en" (optional)}]; '
                  'text "" removes the line',
        "apply": f"rt-apply-edits {out_dir} <edits.json>   (or POST /jobs/<id>/edits on the server)",
        "notes": "Long transcripts: edit in chunks of ~60 lines, one edits file per chunk, applied in order.",
    }
    if terms:
        (out_dir / "edit_terms.txt").write_text(
            "\n".join(f"{t} = {', '.join(said)}" if said else t for t, said in terms.items()) + "\n", encoding="utf-8")
        req["terms"] = "edit_terms.txt  (domain terms and names the speakers may use, right spelling; '= ...' is how it is said)"
    low = low_confidence_rows(out_dir)
    conf = out_dir / "edit_confidence.tsv"
    if low:
        conf.write_text("\n".join(low) + "\n", encoding="utf-8")
        req["confidence"] = ("edit_confidence.tsv  (index<TAB>low-confidence words of the RAW ASR line, "
                             "word(p)): the recogniser was unsure about these words; check them first "
                             "against the context. A listed word may still be right; unlisted words can "
                             "be wrong too.")
    else:
        conf.unlink(missing_ok=True)
    f = out_dir / "word_confidence.json"
    unclear = unclear_rows(json.loads(f.read_text(encoding="utf-8"))["utterances"]) if f.exists() else []
    uf = out_dir / "edit_unclear.tsv"
    if unclear:
        uf.write_text("\n".join(unclear) + "\n", encoding="utf-8")
        req["unclear"] = ("edit_unclear.tsv  (index<TAB>fragment of the RAW ASR line where several neighbouring words are "
                          "unsure): restore what was said when the context makes it clear, otherwise replace the "
                          "fragment with [нерозбірливо]; see the rules.")
    else:
        uf.unlink(missing_ok=True)
    (out_dir / "edit_request.json").write_text(json.dumps(req, ensure_ascii=False, indent=2), encoding="utf-8")
