"""Hybrid ASR router: Whisper does language-ID (and the turns in other languages, i.e. Russian);
turns in `alt_langs` (default uk/en) go to another backend, Parakeet UK by default.

Turns marked `check_words` (possible surzhyk, see lid.maybe_surzhyk) are transcribed by the alt
backend too; when the words of that draft are mostly Ukrainian, the turn becomes Ukrainian and
keeps the draft, otherwise it goes to Whisper as before.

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

from ..util import log, worker_cmd
from ..words import mostly_ukrainian


class Hybrid:
    has_lid = True

    def __init__(self, primary, alt: str, alt_langs=("uk", "en"), isolate: bool = True,
                 free_primary: Callable[[], None] | None = None, make_alt: Callable[[], object] | None = None,
                 after_alt: Callable[[], None] | None = None):
        if not isolate and make_alt is None:
            raise ValueError("in-process Hybrid needs make_alt")
        self.w, self.alt, self.alt_langs = primary, alt, set(alt_langs)
        self.isolate, self.free_primary, self.make_alt = isolate, free_primary, make_alt
        self.after_alt = after_alt
        self.cache: dict[int, dict] = {}  # id(chunk) -> {"text", "words"?}

    def lang_probs(self, audio, allowed):
        return self.w.lang_probs(audio, allowed)

    def prefetch(self, items: list[dict]) -> None:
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
        texts = self._run_child(todo) if self.isolate else self._run_here(todo)
        if texts is None:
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

    def _run_child(self, todo: list[dict]) -> list | None:
        import numpy as np
        with tempfile.TemporaryDirectory() as td:
            npz, out = Path(td) / "in.npz", Path(td) / "out.json"
            np.savez(npz, *[it["chunk"] for it in todo])
            r = subprocess.run(worker_cmd("asr", self.alt, str(npz), str(out)))
            texts = json.loads(out.read_text(encoding="utf-8")) if r.returncode == 0 and out.exists() else None
        if texts is None or len(texts) != len(todo):
            log(f"  {self.alt} worker failed (exit {r.returncode}); these turns fall back to Whisper")
            return None
        return texts

    def _run_here(self, todo: list[dict]) -> list | None:
        be = None
        try:
            be = self.make_alt()
            res = []
            for it in todo:
                segs = be.transcribe(it["chunk"], None, None)
                res.append({"text": " ".join(s["text"] for s in segs).strip(),
                            "words": [w for s in segs for w in s.get("words", [])]})
            return res
        except Exception as e:  # noqa: BLE001  (torch.OutOfMemoryError included)
            log(f"  {self.alt} failed ({type(e).__name__}: {str(e)[:200]}); these turns fall back to Whisper")
            return None
        finally:
            del be  # Parakeet is not needed again in this run
            if self.after_alt:
                self.after_alt()

    def transcribe(self, audio, lang, prompt):
        if id(audio) in self.cache:
            c = self.cache[id(audio)]
            seg = {"text": c["text"]}
            if c.get("words"):
                seg["words"] = c["words"]
            return [seg]
        return self.w.transcribe(audio, lang, prompt)
