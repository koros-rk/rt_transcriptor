"""Background thread that has finished transcripts edited by a model before anybody sees them.
Design: docs/design/transcript-editor.md, sections 4, 6 and 7.

The state is in the recording (`edit_status`); what the model has answered so far is in
<job>/out/edit_state.json, so a restart goes on where it stopped. The transcript files change
once, when all parts are there."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path

from ..config import settings
from ..jobs import JobStore, edit_lock
from ..recordings import RecordingStore
from .guard import check
from .model import Answer, Dropped, Model, Part, Trouble

PART_LINES, PART_WORDS = 60, 3000
BLOCK_CHARS = 160_000     # ~80K tokens of Cyrillic text: a longer prompt costs five times more
BLOCK_OVERLAP = 20        # lines around a block, as context
PAUSES = (5, 20, 60, 300)  # s between the tries of one request
MAX_PAUSE = 900
MAX_SKIPPED = 0.1         # share of lines without a usable answer that is still tolerated
# one message to the owner until an edit succeeds again, not one for every recording
STANDING = ("auth", "billing", "budget", "unavailable")
STATE, EDITS = "edit_state.json", "editor_edits.json"


def build(jobs: JobStore, recs: RecordingStore, on_change: Callable[[], None]) -> "Editor | None":
    """The editor set by RT_EDITORS; None = editing is off."""
    models: list[Model] = []
    for name in settings.editors:
        if name == "haiku":
            if not settings.anthropic_key:
                raise SystemExit("rt-server: RT_EDITORS=haiku needs ANTHROPIC_API_KEY")
            from .haiku import Haiku
            models.append(Haiku(settings.anthropic_key))
        else:
            raise SystemExit(f"rt-server: unknown editor {name!r} in RT_EDITORS (available: haiku)")
    return Editor(jobs, recs, models, on_change) if models else None


def raw_utterances(out: Path) -> list[dict]:
    """The recogniser's lines, also when somebody has edited the transcript already."""
    cur = json.loads((out / "transcript.json").read_text(encoding="utf-8"))
    raw = out / "transcript_raw.json"
    if cur.get("edited") and raw.exists():
        cur = json.loads(raw.read_text(encoding="utf-8"))
    return cur["utterances"]


def forget(out: Path) -> None:
    """A new recognition makes earlier answers worthless."""
    for f in (STATE, EDITS):
        (out / f).unlink(missing_ok=True)


def split(words: list[int]) -> list[tuple[int, int]]:
    """Ranges of lines for one request each; `words` = number of words per line."""
    parts, lo, n = [], 0, 0
    for i, w in enumerate(words):
        if i > lo and (i - lo >= PART_LINES or n + w > PART_WORDS):
            parts.append((lo, i - 1))
            lo, n = i, 0
        n += w
    return parts + [(lo, len(words) - 1)] if words else []


class Talk:
    """One transcript on its way through the model."""

    def __init__(self, rec: dict, job: dict):
        self.rec, self.out = rec, Path(job["out_dir"])
        self.utts = raw_utterances(self.out)
        self.texts = [" ".join(u["text"].split()) for u in self.utts]
        self.rows = [f"{i}\t{u['speaker']}\t{u['lang']}\t{t}" for i, (u, t) in enumerate(zip(self.utts, self.texts))]
        self.rules = (self.out / "edit_rules.md").read_text(encoding="utf-8") if self.utts else ""
        conf = self.out / "edit_confidence.tsv"
        self.conf = conf.read_text(encoding="utf-8").splitlines() if conf.exists() else []
        terms = self.out / "edit_terms.txt"  # the pipeline's copy of the job's --terms
        self.terms = terms.read_text(encoding="utf-8").strip() if terms.exists() else ""
        unclear = self.out / "edit_unclear.tsv"
        self.unclear = unclear.read_text(encoding="utf-8").splitlines() if unclear.exists() else []
        self.places: dict[int, list[str]] = {}  # line -> its unclear fragments, for the guard
        for row in self.unclear:
            n, _, frag = row.partition("\t")
            if n.isdigit():
                self.places.setdefault(int(n), []).append(frag)
        key = hashlib.sha256("\n".join(self.rows).encode()).hexdigest()
        self.state = {"key": key, "done": [], "edits": [], "info": {"usd": 0.0, "seconds": 0.0, "calls": 0, "undone": 0,
                                                                    "skipped": 0, "tokens": {}, "by": []}}
        try:
            old = json.loads((self.out / STATE).read_text(encoding="utf-8"))
            if old["key"] == key:
                self.state = old
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.parts = split([len(t.split()) for t in self.texts])
        self.blocks = self._blocks()

    def _blocks(self) -> list[tuple[int, int]]:
        blocks: list[tuple[int, int]] = []
        for lo, hi in self.parts:
            if blocks and sum(len(r) + 1 for r in self.rows[blocks[-1][0]:hi + 1]) <= BLOCK_CHARS:
                blocks[-1] = (blocks[-1][0], hi)
            else:
                blocks.append((lo, hi))
        return blocks

    def todo(self) -> Iterator[tuple[int, int]]:
        """Ranges without an answer yet."""
        have = {i for lo, hi in self.state["done"] for i in range(lo, hi + 1)}
        for lo, hi in self.parts:
            start = None
            for i in range(lo, hi + 2):
                if i <= hi and i not in have:
                    start = i if start is None else start
                elif start is not None:
                    yield start, i - 1
                    start = None

    def part(self, lo: int, hi: int) -> Part:
        a, b = next((a, b) for a, b in self.blocks if a <= lo <= b)
        if len(self.blocks) > 1:
            a, b = max(0, a - BLOCK_OVERLAP), min(len(self.rows) - 1, b + BLOCK_OVERLAP)
        def near(rows: list[str]) -> str:
            return "\n".join(c for c in rows if len(self.blocks) == 1 or
                             (n := c.split("\t", 1)[0]).isdigit() and a <= int(n) <= b)
        return Part(self.rules, "\n".join(self.rows[a:b + 1]), near(self.conf), lo, hi, unclear=near(self.unclear),
                    terms=self.terms)


class Editor(threading.Thread):
    def __init__(self, jobs: JobStore, recs: RecordingStore, models: list[Model], on_change: Callable[[], None]):
        super().__init__(daemon=True, name="rt-editor")
        self.jobs, self.recs, self.models, self.on_change = jobs, recs, models, on_change
        self.wake = threading.Event()
        self.stop_evt = threading.Event()
        self.pauses: tuple[float, ...] = PAUSES
        self._asked = (0.0, False)

    def run(self) -> None:
        while not self.stop_evt.is_set():
            try:
                if self.step():
                    continue
            except Exception:
                traceback.print_exc()
            self.wake.wait(15.0)
            self.wake.clear()

    def shutdown(self) -> None:
        """The recording in work stays `running` and is taken up again after the start."""
        self.stop_evt.set()
        self.wake.set()
        if self.is_alive():
            self.join(5.0)

    def step(self) -> bool:
        """Edit the oldest waiting transcript. False = there is none."""
        rec = self.recs.next_edit()
        if rec is None:
            return False
        if not self.recs.edit_move(rec, ("pending", "running"), "running"):
            return True
        rec = {**rec, "edit_status": "running"}
        self._asked = (0.0, False)
        talk = None
        try:
            job = self.jobs.get(rec["job_id"])
            if job is None:
                return True
            talk = Talk(rec, job)
            self._edit(talk)
        except Dropped:
            return not self.stop_evt.is_set()
        except Trouble as t:
            self._failed(rec, t.code, talk)
        except Exception as e:
            if self._gone(rec, now=True):  # e.g. its folder was deleted under our hands
                return not self.stop_evt.is_set()
            # the type and the place only: a message could quote the talk
            where = traceback.extract_tb(e.__traceback__)[-1]
            print(f"rt-server: editor: {type(e).__name__} at {Path(where.filename).name}:{where.lineno}",
                  file=sys.stderr, flush=True)
            self._failed(rec, "internal", talk)
        self.on_change()
        return True

    # ---- one transcript ------------------------------------------------------------------
    def _edit(self, talk: Talk) -> None:
        if any(talk.texts):
            trouble: Trouble | None = None
            for model in self.models:
                try:
                    for lo, hi in list(talk.todo()):
                        self._range(talk, model, lo, hi)
                    trouble, clean = None, trouble is None
                    break
                except Trouble as t:
                    self._tell_owner(t.code)
                    trouble, clean = t, False
            if trouble:
                raise trouble
            if talk.state["info"]["skipped"] > max(1, MAX_SKIPPED * len(talk.utts)):
                forget(talk.out)  # a repeat must ask again, not find the same holes
                self._tell_owner("bad_answer")
                raise Trouble("bad_answer")
            if clean:
                self.recs.set_meta("editor_alert", None)
        self._apply(talk)

    def _range(self, talk: Talk, model: Model, lo: int, hi: int, refused: bool = False) -> None:
        info = talk.state["info"]
        for last in (False, True):  # a poor answer is asked for once more
            a = self._ask(talk, model, lo, hi)
            if a.stop == "ok":
                edits, undone, made = self._checked(talk, a.edits, lo, hi)
                if not last and undone >= 3 and undone * 3 > undone + made:
                    continue
                info["undone"] += undone
                return self._save(talk, model, lo, hi, edits)
            if a.stop != "bad":
                break
        if a.stop == "refused" and (refused or lo == hi):
            raise Trouble("refused")
        if lo == hi:
            info["skipped"] += 1
            return self._save(talk, model, lo, hi, [])
        mid = (lo + hi) // 2
        for x, y in ((lo, mid), (mid + 1, hi)):
            self._range(talk, model, x, y, refused or a.stop == "refused")

    def _ask(self, talk: Talk, model: Model, lo: int, hi: int) -> Answer:
        info, part = talk.state["info"], talk.part(lo, hi)
        pauses = iter(self.pauses)
        while True:
            if self._gone(talk.rec, now=True):
                raise Dropped
            limit = settings.editor_monthly_usd
            if limit and self.recs.editor_spend() >= limit:
                raise Trouble("budget")
            t0, usd = time.monotonic(), 0.0
            try:
                a = model.edit(part, lambda: self._gone(talk.rec))
                usd = a.usd
                for k, n in a.usage.items():
                    info["tokens"][k] = info["tokens"].get(k, 0) + n
                return a
            except (Trouble, Dropped) as e:
                usd = e.usd
                if isinstance(e, Dropped) or not e.transient:
                    raise
                pause = next(pauses, None)
                if pause is None:
                    raise
                trouble = e
            finally:
                info["calls"] += 1
                info["seconds"] = round(info["seconds"] + time.monotonic() - t0, 1)
                info["usd"] = round(info["usd"] + usd, 6)
                self.recs.add_editor_spend(usd)
            end = time.monotonic() + min(max(pause, trouble.after or 0), MAX_PAUSE)
            while (left := end - time.monotonic()) > 0:
                if self._gone(talk.rec):
                    raise Dropped
                self.stop_evt.wait(min(left, 1.0))

    def _checked(self, talk: Talk, edits: list, lo: int, hi: int) -> tuple[list[dict], int, int]:
        new: dict[int, dict] = {}
        for e in edits if isinstance(edits, list) else []:
            if isinstance(e, dict) and type(e.get("i")) is int and lo <= e["i"] <= hi and isinstance(e.get("text"), str):
                new[e["i"]] = e
        res, undone, made = [], 0, 0
        for i, e in sorted(new.items()):
            text, n, bad = check(talk.texts[i], e["text"], talk.utts[i]["lang"], talk.places.get(i, ()))
            undone, made = undone + len(bad), made + n
            if n:
                lang = {"lang": e["lang"]} if not bad and e.get("lang") in ("uk", "ru", "en") else {}
                res.append({"i": i, "text": text, **lang})
        return res, undone, made

    def _save(self, talk: Talk, model: Model, lo: int, hi: int, edits: list[dict]) -> None:
        st = talk.state
        st["done"].append([lo, hi])
        st["edits"] += edits
        if model.name not in st["info"]["by"]:
            st["info"]["by"].append(model.name)
        with edit_lock(talk.rec["job_id"]):
            if self._gone(talk.rec, now=True):
                raise Dropped
            _write(talk.out / STATE, st)

    def _apply(self, talk: Talk) -> None:
        with edit_lock(talk.rec["job_id"]):  # a new recognition waits for us, or we see that it was asked for
            if self._gone(talk.rec, now=True):
                raise Dropped
            edits = sorted(talk.state["edits"], key=lambda e: e["i"])
            if edits:
                _write(talk.out / EDITS, edits)
                try:
                    r = subprocess.run([settings.apply_cmd, str(talk.out), str(talk.out / EDITS)], capture_output=True,
                                       timeout=120)
                except (OSError, subprocess.TimeoutExpired):
                    raise Trouble("apply") from None
                if r.returncode != 0:
                    raise Trouble("apply")
            info = {**talk.state["info"], "lines": len(talk.utts), "changed": len(edits)}
            self.recs.edit_move(talk.rec, ("running",), "done", edit_error=None, edit_info=json.dumps(info))
            (talk.out / STATE).unlink(missing_ok=True)
        print(f"rt-server: editor: {info['lines']} lines, {len(edits)} changed, {info['undone']} changes undone, "
              f"{info['calls']} requests, ${info['usd']:.4f}", flush=True)

    def _gone(self, rec: dict, now: bool = False) -> bool:
        """The result is not needed. Asked for every event of an answer, so looked up at most once a second."""
        if self.stop_evt.is_set():
            return True
        at, res = self._asked
        if now or time.monotonic() - at > 1.0:
            res = not self.recs.edit_is(rec, "running")
            self._asked = (time.monotonic(), res)
        return res

    def _failed(self, rec: dict, code: str, talk: Talk | None) -> None:
        if code in ("internal", "apply"):
            self._tell_owner(code)
        info = json.dumps(talk.state["info"]) if talk else None
        self.recs.edit_move(rec, ("running",), "failed", edit_error=code, edit_info=info)
        print(f"rt-server: editor: failed ({code})", file=sys.stderr, flush=True)

    def _tell_owner(self, code: str) -> None:
        if code in STANDING:
            if self.recs.meta("editor_alert") == code:
                return
            self.recs.set_meta("editor_alert", code)
        if settings.bot_admins:
            self.recs.emit("editor_problem", to=list(settings.bot_admins), reason=code)


def _write(p: Path, data) -> None:
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
