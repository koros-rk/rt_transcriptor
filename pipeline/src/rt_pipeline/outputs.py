"""Transcript files (md / txt / srt / json) and the headless edit request."""

from __future__ import annotations

import json
from pathlib import Path

from .config import PROMPTS
from .util import ts


def write_outputs(utts: list[dict], out_dir: Path, src: Path, meta: dict) -> None:
    md = [f"# Транскрипція: {src.name}", "",
          f"_Модель: {meta['asr_model']} · мова: {meta['lang']} · спікерів: {meta['speakers']}_", ""]
    md += [f"**[{ts(u['start'])}] {u['speaker']}** `{u['lang']}`: {u['text']}\n" for u in utts]
    (out_dir / "transcript.md").write_text("\n".join(md), encoding="utf-8")

    (out_dir / "transcript.txt").write_text(
        "\n".join(f"[{ts(u['start'])}] {u['speaker']}: {u['text']}" for u in utts) + "\n", encoding="utf-8")

    srt = [f"{i}\n{ts(u['start'], True)} --> {ts(u['end'], True)}\n{u['speaker']}: {u['text']}\n"
           for i, u in enumerate(utts, 1)]
    (out_dir / "transcript.srt").write_text("\n".join(srt), encoding="utf-8")

    (out_dir / "transcript.json").write_text(
        json.dumps({"source": str(src), **meta, "utterances": utts}, ensure_ascii=False, indent=2),
        encoding="utf-8")


def write_edit_request(out_dir: Path, edited_by: str | None) -> None:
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
    (out_dir / "edit_request.json").write_text(json.dumps(req, ensure_ascii=False, indent=2), encoding="utf-8")
