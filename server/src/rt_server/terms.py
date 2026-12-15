"""Domain terms of a job: the pipeline's `--terms FILE` (docs/interfaces.md, "Terms file").

Users keep named lists (UserStore: table `terms`); a job gets a copy of its list in its own folder,
<jobs>/<id>/terms.txt, next to out/ (never served by the file routes). The copy is what the
pipeline reads on every run of the job, so a rerun or a retry uses the same terms even when the
list was changed or deleted since. A list is private: its text is never logged and never shown to
another user; errors name a line number, not its text.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

MAX_BYTES = 64 * 1024   # UTF-8; the owner's list of ~800 lines is ~17 KB
MAX_LINES = 5000
MAX_LINE = 500          # characters
MAX_LISTS = 20          # per user
NAME = re.compile(r"[\w][\w .+-]{0,39}")  # letters of any script, digits, space . + - _
FILE = "terms.txt"


class TermsError(ValueError):
    pass


def check_name(name: str) -> str:
    name = " ".join(name.split())
    if not NAME.fullmatch(name):
        raise TermsError("list name: 1-40 letters, digits, spaces or . + - _")
    return name


def clean(text: str | bytes) -> str:
    """The list as the pipeline will read it; TermsError if it is too large or not text."""
    if isinstance(text, bytes):
        if len(text) > MAX_BYTES:
            raise TermsError(f"terms: at most {MAX_BYTES // 1024} KB")
        try:
            text = text.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise TermsError("terms: not UTF-8 text") from None
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise TermsError(f"terms: at most {MAX_BYTES // 1024} KB")
    lines = text.split("\n")
    if len(lines) > MAX_LINES:
        raise TermsError(f"terms: at most {MAX_LINES} lines")
    for n, line in enumerate(lines, 1):
        if len(line) > MAX_LINE:
            raise TermsError(f"terms: line {n} is longer than {MAX_LINE} characters")
        if any(ord(ch) < 32 and ch != "\t" for ch in line):
            raise TermsError(f"terms: line {n} has control characters")
    return text.strip("\n") + "\n" if text.strip() else ""


def count(text: str) -> int:
    """Terms in a list (lines that are not empty or comments), as the pipeline counts them."""
    return sum(1 for line in text.splitlines() if re.sub(r"(^|\s)#.*", "", line).partition("=")[0].strip())


def job_file(job_dir: Path) -> Path:
    return Path(job_dir) / FILE


def write_job(job_dir: Path, text: str | None) -> None:
    """Set the terms of a job (None or empty: no terms). Owner-only file, replaced atomically."""
    f = job_file(job_dir)
    if not text or not text.strip():
        f.unlink(missing_ok=True)
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    tmp.replace(f)


def of_job(job_dir: Path) -> int | None:
    """Number of terms the job runs with (None: no terms file)."""
    try:
        return count(job_file(job_dir).read_text(encoding="utf-8"))
    except OSError:
        return None
