"""Diarization turns -> ASR chunks; ASR chunks -> utterances."""

from __future__ import annotations

from .config import MIN_TURN


def merge_turns(turns: list[tuple[float, float, str]], max_gap: float = 1.0,
                max_len: float = 30.0, min_turn: float = MIN_TURN) -> list[tuple[float, float, str]]:
    """Drop micro-turns, then join adjacent turns of one speaker into chunks ≤ 30 s."""
    out: list[list] = []
    for s, e, spk in turns:
        if e - s < min_turn:
            continue
        if out and out[-1][2] == spk and s - out[-1][1] <= max_gap and e - out[-1][0] <= max_len:
            out[-1][1] = e
        else:
            out.append([s, e, spk])
    return [tuple(t) for t in out]


def fixed_windows(duration: float, size: float = 30.0) -> list[tuple[float, float, str]]:
    n = max(1, int(duration // size) + 1)
    return [(i * size, min((i + 1) * size, duration), "SPEAKER_00") for i in range(n) if i * size < duration]


def group_utterances(chunks: list[dict], max_gap: float = 1.5) -> list[dict]:
    """Join consecutive chunks of the same speaker into one readable reply."""
    utts: list[dict] = []
    for c in chunks:
        u = utts[-1] if utts else None
        if u and u["speaker"] == c["speaker"] and c["start"] - u["end"] <= max_gap:
            u["text"] += " " + c["text"]
            u["end"] = c["end"]
            if c["lang"] not in u["lang"].split("+"):
                u["lang"] += "+" + c["lang"]
        else:
            utts.append(dict(c))
    return utts


def rename_speakers(utts: list[dict]) -> None:
    """SPEAKER_03 -> 'Спікер 1' in order of first appearance."""
    mapping: dict[str, str] = {}
    for u in utts:
        mapping.setdefault(u["speaker"], f"Спікер {len(mapping) + 1}")
        u["speaker"] = mapping[u["speaker"]]
