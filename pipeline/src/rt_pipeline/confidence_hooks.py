"""Glue for backends: compute word confidence without ever failing or changing a transcript."""

from __future__ import annotations

import os

from .util import log

_warned: set[str] = set()


def enabled() -> bool:
    return os.environ.get("RT_WORD_CONFIDENCE", "1") != "0"


def warn_once(e: Exception) -> None:
    key = type(e).__name__
    if key not in _warned:
        _warned.add(key)
        log(f"  word confidence unavailable ({key}: {str(e)[:160]})")


def add_words_safely(fn, segments, *args) -> None:
    """fn(segments, *args) adds "words" to each segment; on any error the segments are left as
    they are (logged once per error type)."""
    if not enabled() or not segments:
        return
    try:
        fn(segments, *args)
    except Exception as e:  # noqa: BLE001  (confidence is an extra, never a reason to fail)
        warn_once(e)
        for s in segments:
            s.pop("words", None)
