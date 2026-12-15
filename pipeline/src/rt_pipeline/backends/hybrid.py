"""Hybrid ASR router: Whisper does language-ID; turns in `alt_langs` (default uk/en) go to another
backend, Parakeet UK by default; Russian turns go to `ru` (GigaAM), or to Whisper without it, as do
all other languages and the turns of a backend that failed.

Turns marked `check_words` (possible surzhyk, see lid.maybe_surzhyk) are transcribed by the alt
backend too; when the words of that draft are mostly Ukrainian, the turn becomes Ukrainian and
keeps the draft, otherwise it goes to Whisper as before.

Short turns are then heard once more with their neighbours (wide.py), when the backend reports word
times; if that fails, they keep the first text.

  isolate=True   the alt backend runs in a child process (`workers asr`); macOS needs this
                 because torch and MLX must not share a process. `free_primary` releases
                 Whisper memory while the child runs.
  isolate=False  the alt backend runs in this process (Linux, one GPU context).

Any failure of the alt backend (including running out of GPU memory) is logged and those turns
fall back to Whisper instead of failing the job after diarization and language-ID.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from .. import netlock, wide
from ..util import log, worker_cmd
from ..words import mostly_ukrainian


def joined(segs: list[dict]) -> dict:
    """Segments of one alt-backend call as one result."""
    return {"text": " ".join(s["text"] for s in segs).strip(),
            "words": [w for s in segs for w in s.get("words", [])],
            "times": [t for s in segs for t in s.get("times", [])]}


class Hybrid:
    has_lid = True

    def __init__(self, primary, alt: str, alt_langs=("uk", "en"), isolate: bool = True,
                 free_primary: Callable[[], None] | None = None, make_alt: Callable[[], object] | None = None,
                 after_alt: Callable[[], None] | None = None, ru: str | None = None):
        if not isolate and make_alt is None:
            raise ValueError("in-process Hybrid needs make_alt")
        self.w, self.alt, self.alt_langs = primary, alt, set(alt_langs)
        self.isolate, self.free_primary, self.make_alt = isolate, free_primary, make_alt
        self.after_alt, self.ru = after_alt, ru
        self.cache: dict[int, dict] = {}  # id(chunk) -> {"text", "words"?}
        self._be, self._used = None, False  # the alt backend while prefetch() runs

    def lang_probs(self, audio, allowed):
        return self.w.lang_probs(audio, allowed)

    def prefetch(self, items: list[dict], audio=None, pad_s: float = 0.0) -> None:
        """`audio` = the whole recording the items are cut from; without it short turns stay as they are."""
        try:
            self._prefetch(items, audio, pad_s)
        finally:
            self._be = None  # Parakeet is not needed again in this run
            if self.after_alt and self._used:
                self.after_alt()
        if self.ru:
            self._russian(items, audio, pad_s)

    def _prefetch(self, items: list[dict], audio, pad_s: float) -> None:
        check = [it for it in items if it.get("check_words") and it["lng"] not in self.alt_langs
                 and "uk" in self.alt_langs]
        todo = [it for it in items if it["lng"] in self.alt_langs] + check
        if not todo:
            return
        if self.free_primary:
            # e.g. mac: free Whisper (~1.6 GB) while the torch child holds Parakeet (~2.5 GB); it
            # is reloaded lazily from the local cache for the Russian turns afterwards
            self.free_primary()
        log(f"  {self.alt}: {len(todo)} of {len(items)} turns ({'/'.join(sorted(self.alt_langs))})"
            + (f", {len(check)} of them to check for surzhyk" if check else ""))
        texts = self._run([it["chunk"] for it in todo])
        if texts is None:
            log("  these turns fall back to Whisper")
            return
        moved = 0
        for it, t in zip(todo, texts):
            t = t if isinstance(t, dict) else {"text": t}
            if it["lng"] not in self.alt_langs:
                if not mostly_ukrainian(t["text"]):
                    continue
                it["lng"] = "uk"
                moved += 1
            self.cache[id(it["chunk"])] = t
        if check:
            log(f"  surzhyk: {moved} of {len(check)} turns taken for Russian are Ukrainian by their words")
        if audio is not None:
            self._widen(items, audio, pad_s)

    def _widen(self, items: list[dict], audio, pad_s: float) -> None:
        wins = [w for w in wide.windows(items, self.alt_langs) if id(items[w["i"]]["chunk"]) in self.cache]
        if not wins or not any(c.get("times") for c in self.cache.values()):  # no word times: cannot cut
            return
        res = self._run([wide.cut(audio, w, pad_s) for w in wins])
        if res is None:
            log("  short turns keep the text made without their neighbours")
            return
        self._take_own_words(items, wins, res, pad_s)

    def _russian(self, items: list[dict], audio, pad_s: float) -> None:
        """Always a child process: third-party model code runs without network (netlock.py)."""
        todo = [it for it in items if it["lng"] == "ru" and id(it["chunk"]) not in self.cache]
        if not todo:
            return
        if self.free_primary:
            self.free_primary()
        log(f"  {self.ru}: {len(todo)} of {len(items)} turns (ru)")
        wins = wide.windows(items, {"ru"}) if audio is not None else []
        res = self._run_child([it["chunk"] for it in todo] + [wide.cut(audio, w, pad_s) for w in wins], self.ru)
        if res is None:
            log("  these turns fall back to Whisper")
            return
        for it, r in zip(todo, res):
            self.cache[id(it["chunk"])] = r
        if wins:
            self._take_own_words(items, wins, res[len(todo):], pad_s)

    def _take_own_words(self, items: list[dict], wins: list[dict], res: list[dict], pad_s: float) -> None:
        changed = 0
        for w, r in zip(wins, res):
            own = wide.own_words(w, items, [t for _, t in r["times"]], pad_s)
            new = {"text": " ".join(r["times"][n][0] for n in own)}
            if len(r["words"]) == len(r["times"]):
                new["words"] = [r["words"][n] for n in own]
            k = id(items[w["i"]]["chunk"])
            best = wide.choose(self.cache[k], new)
            changed += best["text"] != self.cache[k]["text"]
            self.cache[k] = best
        log(f"  {len(wins)} short turns heard with their neighbours, {changed} changed")

    def _run(self, chunks: list) -> list | None:
        return self._run_child(chunks) if self.isolate else self._run_here(chunks)

    def _run_child(self, chunks: list, name: str | None = None) -> list | None:
        name = name or self.alt
        import numpy as np
        with tempfile.TemporaryDirectory() as td:
            npz, out = Path(td) / "in.npz", Path(td) / "out.json"
            np.savez(npz, *chunks)
            r = subprocess.run((netlock.wrap if name == self.ru else list)(worker_cmd("asr", name, str(npz), str(out))))
            texts = json.loads(out.read_text(encoding="utf-8")) if r.returncode == 0 and out.exists() else None
        if texts is None or len(texts) != len(chunks):
            log(f"  {name} worker failed (exit {r.returncode})")
            return None
        return texts

    def _run_here(self, chunks: list) -> list | None:
        self._used = True
        try:
            if self._be is None:
                self._be = self.make_alt()
            return [joined(self._be.transcribe(c, None, None)) for c in chunks]
        except Exception as e:  # noqa: BLE001  (torch.OutOfMemoryError included)
            log(f"  {self.alt} failed ({type(e).__name__}: {str(e)[:200]})")
            return None

    def transcribe(self, audio, lang, prompt):
        if id(audio) in self.cache:
            c = self.cache[id(audio)]
            seg = {"text": c["text"]}
            if c.get("words"):
                seg["words"] = c["words"]
            return [seg]
        return self.w.transcribe(audio, lang, prompt)
