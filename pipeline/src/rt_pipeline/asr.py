"""Per-turn transcription driver (backend-agnostic; backends come from the platform)."""

from __future__ import annotations

import time

from .config import CONTEXT_LOGPROB, SR
from .filters import is_hallucination, is_loop, norm_text
from .lid import maybe_surzhyk, pick_lang, script_lang, speaker_priors
from .platforms import get_platform
from .util import log


def transcribe_turns(audio, turns: list[tuple[float, float, str]], model: str,
                     lang: str | None, allowed: list[str], prompt: str | None,
                     debug: list | None = None, pad_s: float = 0.15, context: bool = False,
                     beams: int = 1) -> list[dict]:
    """Transcribe each speaker turn separately so language is detected per turn.

    Whisper normally picks one language from the first 30 s of the whole file; in mixed
    uk/ru/en talks that makes it transcribe (or translate) everything in that one language.
    Short turns get the speaker's usual language unless language-ID is confident, and
    phantom phrases are filtered out.
    """
    be = get_platform().make_backend(model, beams)
    log(f"ASR: {model} ({type(be).__name__}), {len(turns)} turns, "
        f"lang={lang or 'auto:' + ','.join(allowed)}, pad={pad_s}s, context={context}, beams={beams}")
    if prompt and getattr(be, "ru", None):
        log(f"  the prompt is only for Whisper; Russian turns go to {be.ru}")
    t0 = time.time()
    pad = int(pad_s * SR)

    items = []
    for s, e, spk in turns:
        chunk = audio[max(0, int(s * SR) - pad): int(e * SR) + pad]
        items.append({"speaker": spk, "start": s, "end": e, "dur": e - s, "chunk": chunk})

    # pass 1: language-ID for every chunk (encoder only, cheap)
    pri: dict = {}
    if not lang and be.has_lid:
        for it in items:
            it["probs"] = be.lang_probs(it["chunk"], allowed)
        pri = speaker_priors(items, allowed)
        for spk, p in pri.items():
            log(f"  {spk} language prior: " + ", ".join(f"{l}={v:.2f}" for l, v in p.items()))

    for it in items:
        it["lng"] = (lang or pick_lang(it, pri)) if be.has_lid else lang
        it["check_words"] = not lang and "uk" in allowed and maybe_surzhyk(it, pri)
    if hasattr(be, "prefetch"):
        be.prefetch(items, audio, pad_s)

    # pass 2: transcription
    utts, dropped, loops, history = [], 0, 0, {}
    for i, it in enumerate(items, 1):
        lng = it["lng"]
        p = prompt
        hist = history.get((it["speaker"], lng), "")
        if context and hist:  # same speaker + same language only: no language bleed
            p = ((prompt + " ") if prompt else "") + hist[-300:]
        segs = be.transcribe(it["chunk"], lng, p)
        if p != prompt and is_loop(" ".join(s["text"] for s in segs)):
            loops += 1  # a loop usually comes from the context: once more without it
            segs = be.transcribe(it["chunk"], lng, prompt)
        if not lng:  # backend without language-ID and no --lang: label by alphabet
            lng = script_lang(" ".join(s["text"] for s in segs), allowed)
        keep, kept_words, sure = [], [], []
        for seg in segs:
            bad = is_hallucination(seg, it["dur"]) or is_loop(seg["text"]) or (
                bool(keep) and norm_text(seg["text"]) == norm_text(keep[-1]))  # repeated segment
            dropped += bad
            if not bad:
                keep.append(seg["text"].strip())
                kept_words += seg.get("words") or []
                if seg.get("avg_logprob", 0) >= CONTEXT_LOGPROB:
                    sure.append(seg["text"].strip())
            if debug is not None:
                debug.append({"speaker": it["speaker"], "start": round(it["start"], 2),
                              "dur": round(it["dur"], 2), "lang": lng,
                              "probs": {k: round(v, 3) for k, v in it.get("probs", {}).items()},
                              "no_speech": round(seg.get("no_speech_prob", 0), 3),
                              "logprob": round(seg.get("avg_logprob", 0), 3),
                              "dropped": bad, "text": seg["text"].strip()})
        text = " ".join(keep).strip()
        if text:
            key, known = (it["speaker"], lng), " ".join(sure)
            # a repeated or unsure text in the context makes Whisper repeat it in the next turns
            if known and not is_loop(known) and not history.get(key, "").endswith(known):
                history[key] = (history.get(key, "") + " " + known)[-1000:]
            u = {"speaker": it["speaker"], "start": round(it["start"], 2),
                 "end": round(it["end"], 2), "lang": lng, "text": text}
            if kept_words:
                u["_words"] = kept_words  # per-word confidence; removed before the transcript is written
            utts.append(u)
        if i % 25 == 0:
            log(f"  {i}/{len(items)} turns")
    log(f"ASR done in {time.time() - t0:.0f}s, dropped {dropped} hallucinated segments"
        + (f", {loops} looped turns repeated without context" if loops else ""))
    return utts
