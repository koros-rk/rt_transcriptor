"""Readable transcript files with and without diarization (install notes item 11)."""
import json

from rt_pipeline.edits import apply_edits
from rt_pipeline.outputs import write_outputs

UTTS = [{"speaker": "Спікер 1", "start": 0.0, "end": 2.5, "lang": "uk", "text": "Добрий день."},
        {"speaker": "Спікер 1", "start": 3.0, "end": 5.0, "lang": "en", "text": "Let's start."}]
META = {"asr_model": "hybrid", "lang": "auto (en, uk)", "speakers": 1, "duration_sec": 5.0}


def _files(d):
    return {k: (d / f"transcript.{k}").read_text(encoding="utf-8") for k in ("md", "txt", "srt", "json")}


def test_diarized_keeps_speaker_labels(tmp_path):
    write_outputs([dict(u) for u in UTTS], tmp_path, tmp_path / "a.mp3", {**META, "diarized": True})
    f = _files(tmp_path)
    assert f["txt"] == "[00:00:00] Спікер 1: Добрий день.\n[00:00:03] Спікер 1: Let's start.\n"
    assert "**[00:00:00] Спікер 1** `uk`: Добрий день." in f["md"] and "спікерів: 1" in f["md"]
    assert "Спікер 1: Let's start." in f["srt"]


def test_old_transcript_without_key_counts_as_diarized(tmp_path):
    write_outputs([dict(u) for u in UTTS], tmp_path, tmp_path / "a.mp3", dict(META))
    assert "Спікер 1:" in _files(tmp_path)["txt"]


def test_no_diarize_drops_speaker_prefix_but_json_keeps_it(tmp_path):
    write_outputs([dict(u) for u in UTTS], tmp_path, tmp_path / "a.mp3", {**META, "diarized": False})
    f = _files(tmp_path)
    assert f["txt"] == "[00:00:00] Добрий день.\n[00:00:03] Let's start.\n"
    assert "Спікер" not in f["md"] and "Спікер" not in f["srt"] and "Спікер" not in f["txt"]
    assert "**[00:00:00]** `uk`: Добрий день." in f["md"] and "без розділення на спікерів" in f["md"]
    assert "00:00:03,000 --> 00:00:05,000\nLet's start.\n" in f["srt"]
    doc = json.loads(f["json"])
    assert doc["diarized"] is False and all(u["speaker"] == "Спікер 1" for u in doc["utterances"])


def test_no_diarize_survives_apply_edits(tmp_path):
    write_outputs([dict(u) for u in UTTS], tmp_path, tmp_path / "a.mp3", {**META, "diarized": False})
    (tmp_path / "e.json").write_text(json.dumps([{"i": 1, "text": "Let us start."}]), encoding="utf-8")
    apply_edits(tmp_path, tmp_path / "e.json")
    f = _files(tmp_path)
    assert f["txt"] == "[00:00:00] Добрий день.\n[00:00:03] Let us start.\n"
    assert json.loads(f["json"])["diarized"] is False
