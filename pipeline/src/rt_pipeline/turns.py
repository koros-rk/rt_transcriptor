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


def pause_windows(wav, duration: float, max_len: float = 30.0, noise_db: int = -35,
                  min_pause: float = 0.3) -> list[tuple[float, float, str]]:
    """Speech segments cut at pauses (ffmpeg silencedetect), joined into chunks <= max_len s.

    Fallback when pyannote cannot run (no HF token): language-ID then works per phrase, as with
    diarization turns, instead of per fixed 30 s window that mixes two speakers' languages.
    """
    import re
    import subprocess
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(wav), "-af",
                        f"silencedetect=noise={noise_db}dB:d={min_pause}", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    speech, t = [], 0.0
    for s0, s1 in zip(starts, ends + [duration] * (len(starts) - len(ends))):
        if s0 > t:
            speech.append((t, s0))
        t = s1
    if t < duration:
        speech.append((t, duration))
    out: list[tuple[float, float]] = []
    for a, b in speech:
        while b - a > max_len:  # a long stretch without pauses: hard cut
            out.append((a, a + max_len))
            a += max_len
        out.append((a, b))
    # merge_turns() later joins neighbours (gap <= 1 s) into chunks <= 30 s, as for diarized turns
    return [(a, b, "SPEAKER_00") for a, b in out if b - a >= MIN_TURN] or fixed_windows(duration, max_len)


def group_utterances(chunks: list[dict], max_gap: float = 1.5) -> list[dict]:
    """Join consecutive chunks of the same speaker into one readable reply."""
    utts: list[dict] = []
    for c in chunks:
        u = utts[-1] if utts else None
        if u and u["speaker"] == c["speaker"] and c["start"] - u["end"] <= max_gap:
            u["text"] += " " + c["text"]
            u["end"] = c["end"]
            if "_words" in u or "_words" in c:
                u["_words"] = u.get("_words", []) + c.get("_words", [])
            if c["lang"] not in u["lang"].split("+"):
                u["lang"] += "+" + c["lang"]
        else:
            u = dict(c)
            if "_words" in u:
                u["_words"] = list(u["_words"])  # never share (and later extend) the chunk's list
            utts.append(u)
    return utts


def rename_speakers(utts: list[dict]) -> None:
    """SPEAKER_03 -> 'Спікер 1' in order of first appearance."""
    mapping: dict[str, str] = {}
    for u in utts:
        mapping.setdefault(u["speaker"], f"Спікер {len(mapping) + 1}")
        u["speaker"] = mapping[u["speaker"]]
