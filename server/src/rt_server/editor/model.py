"""What an editor model gets and gives back. An adapter only builds the request and reads the answer;
splitting, retries, checks and accounting are in service.py."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol


@dataclass
class Part:
    """Lines lo..hi of a transcript to edit, with the text around them."""
    rules: str
    rows: str            # "index<TAB>speaker<TAB>language<TAB>text" lines, the same for many parts
    low_confidence: str  # words the recogniser was not sure of
    lo: int
    hi: int
    unclear: str = ""   # "index<TAB>fragment": places to restore or to mark [нерозбірливо]
    terms: str = ""     # edit_terms.txt: the right spelling of the job's domain terms


@dataclass
class Answer:
    stop: Literal["ok", "long", "refused", "bad"]  # long = cut off, bad = not the agreed format
    edits: list[dict] = field(default_factory=list)  # [{"i", "text", "lang"?}]
    usage: dict = field(default_factory=dict)        # token counts
    usd: float = 0.0


class Trouble(Exception):
    """The model gave no answer. `code` is for people and logs and never holds text of the talk."""

    def __init__(self, code: str, transient: bool = False, after: float | None = None, usd: float = 0.0):
        super().__init__(code)
        self.code, self.transient, self.after, self.usd = code, transient, after, usd


class Dropped(Exception):
    """The result is not needed any more: the recording was deleted, reopened or recognised again,
    or the server is stopping."""

    def __init__(self, usd: float = 0.0):
        super().__init__("dropped")
        self.usd = usd


class Model(Protocol):
    name: str

    def edit(self, part: Part, dropped: Callable[[], bool]) -> Answer: ...
