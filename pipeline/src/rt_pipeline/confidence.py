"""Per-word ASR confidence, kept apart from the transcript (word_confidence.json).

Whisper (MLX and openai-whisper): after the normal decode, one teacher-forced forward pass per
30-s window over the decoded text tokens gives each token's probability given the audio (the
same quantity Whisper's own word-timestamp code reports as `probability`, without its timing
and without the window shifts `word_timestamps=True` would cause: the transcript text is
unchanged). Tokens are grouped into words by the tokenizer's own word split and punctuation
merge; a word's score is the mean of its token probabilities.

Parakeet TDT (transformers): the probability of every emitted token is read from the joint
network's logits during greedy decoding (no change to the decisions); a word (SentencePiece
pieces from one "▁" to the next) scores the mean of its token probabilities.

Scores are 0..1 and not calibrated across the two models: the hand-off uses per-model
thresholds (LOW_CONF) chosen on the eval set.
"""

from __future__ import annotations

from typing import Callable

import numpy as np

# Whisper's defaults (transcribe.py) for attaching punctuation to the neighbouring word
PREPEND = "\"'“¿([{-"
APPEND = "\"'.。,，!！?？:：”)]}、"

# per-model "low confidence" thresholds for the post-edit hand-off. Eval set (21 samples, 8.5k
# words, 10 % wrong vs the verbatim reference), p < 0.8 flags: Parakeet 9.9 % of words, 42 % of
# them wrong, 39 % of its errors; Whisper 12.8 %, 35 % wrong, 47 % of its errors (AUROC 0.81 /
# 0.83). See docs/word-confidence.md.
LOW_CONF = {"whisper": 0.8, "parakeet": 0.8, "gigaam": 0.7}  # gigaam: its lowest ~6 % of words


def whisper_segment_words(segments: list[dict], window_probs: Callable[[int, list[int]], np.ndarray],
                          tokenizer, word_timing_cls, merge_punctuations) -> list[list[tuple[str, float]]]:
    """Words with probabilities for each Whisper segment.

    segments      Whisper segments (need "seek" and "tokens", as returned by transcribe())
    window_probs  (seek, text_tokens) -> probability of each text token in the window at `seek`
    Returns one list of (word, p) per segment, in segment order.
    """
    out: list[list[tuple[str, float]]] = [[] for _ in segments]
    groups: dict[int, list[int]] = {}
    for k, s in enumerate(segments):
        groups.setdefault(int(s.get("seek", 0)), []).append(k)
    for seek, idxs in groups.items():
        per_seg = [[t for t in segments[k]["tokens"] if t < tokenizer.eot] for k in idxs]
        text_tokens = [t for ts in per_seg for t in ts]
        if not text_tokens:
            continue
        probs = np.asarray(window_probs(seek, text_tokens), dtype=np.float64)
        words, word_tokens = tokenizer.split_to_word_tokens(text_tokens + [tokenizer.eot])
        if len(word_tokens) <= 1:
            continue
        bounds = np.pad(np.cumsum([len(t) for t in word_tokens[:-1]]), (1, 0))
        timings = [word_timing_cls(w, list(t), 0.0, 0.0, float(np.mean(probs[i:j])))
                   for w, t, i, j in zip(words[:-1], word_tokens[:-1], bounds[:-1], bounds[1:])]
        merge_punctuations(timings, PREPEND, APPEND)
        wi = 0
        for k, toks in zip(idxs, per_seg):  # hand the words back to their segments (as Whisper does)
            saved = 0
            while wi < len(timings) and saved < len(toks):
                t = timings[wi]
                if t.word.strip():
                    out[k].append((t.word.strip(), round(t.probability, 4)))
                saved += len(t.tokens)
                wi += 1
    return out


def sentencepiece_words(pieces: list[str], probs: list[float]) -> list[tuple[str, float]]:
    """Group SentencePiece tokens ("▁" starts a word) into (word, mean token probability)."""
    words: list[tuple[list[str], list[float]]] = []
    for piece, p in zip(pieces, probs):
        if piece.startswith("▁") or not words:
            words.append(([piece.lstrip("▁")], [p]))
        else:
            words[-1][0].append(piece)
            words[-1][1].append(p)
    return [("".join(ws), round(float(np.mean(ps)), 4)) for ws, ps in words if "".join(ws).strip()]


def pack(words: list[tuple[str, float]], model: str) -> list[list]:
    """Compact JSON form of one segment's words: [[word, p, model], ...]."""
    return [[w, p, model] for w, p in words]
