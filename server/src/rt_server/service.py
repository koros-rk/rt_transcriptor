"""Job operations of the admin/local caller, for the HTTP routes (/jobs*, api.py).

Every operation takes the caller (`Principal`) first. The /jobs operations are the admin's: the
Guard lets only the local admin (RT_API_KEY) reach /jobs, and the check here keeps it so for any
other caller (a person's token). Errors are `ServiceError(status, detail)`: the app answers them as
HTTP errors."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import IO, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import __version__
from .config import settings
from .editor import service as editing
from .jobs import JobStore, Worker, drop_remote_call, edit_lock, job_view
from .recordings import RecordingStore
from . import terms as job_terms
from .users import Principal

ADMIN = Principal("admin", "admin")
MAX_EDITS = 5000  # lines in one apply_edits batch


class ServiceError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status, self.detail = status, detail


class JobOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo ("speaker") must not be silently ignored

    mode: Literal["headless", "model"] = "headless"
    llm: str | None = Field(None, description="local LLM for mode=model (default qwen3.5-9b)")
    speakers: int | None = Field(None, ge=1, le=20)
    min_speakers: int | None = Field(None, ge=1, le=20)
    max_speakers: int | None = Field(None, ge=1, le=20)
    lang: Literal["uk", "ru", "en"] | None = None
    langs: str | None = Field(None, pattern=r"^(uk|ru|en)(,(uk|ru|en))*$")
    prompt: str | None = Field(None, max_length=2000, description="hint for Whisper (Russian) turns")
    terms: str | None = Field(None, max_length=job_terms.MAX_BYTES,
                              description="domain terms, the text of a terms file (docs/interfaces.md)")
    model: str | None = Field(None, description="ASR backend (default hybrid)")
    preproc: Literal["none", "norm", "speech", "denoise", "nlm"] | None = None
    no_diarize: bool = False
    no_mp3: bool = False
    overlap: bool = False
    debug: bool = False


class PathJob(BaseModel):
    path: str
    terms_path: str | None = Field(None, description="a terms file on the server machine (as `path`)")
    options: JobOptions = JobOptions()


class Rerun(BaseModel):
    prompt: str | None = Field(None, max_length=2000)
    terms: str | None = Field(None, max_length=job_terms.MAX_BYTES, description='new terms; "" = none')
    terms_path: str | None = None
    options: JobOptions | None = None


class Edit(BaseModel):
    """One changed line: `text` replaces the line ("" removes it); without `text` only `lang`
    changes (same as rt-apply-edits)."""
    model_config = ConfigDict(extra="forbid")

    i: int = Field(ge=0)
    text: str | None = None
    lang: Literal["uk", "ru", "en"] | None = None

    @model_validator(mode="after")
    def _changes_something(self):
        if self.text is None and self.lang is None:
            raise ValueError("an edit needs 'text' (new text, \"\" removes the line) and/or 'lang'")
        return self


def validate(model: type[BaseModel], data, what: str = ""):
    """A model from plain data (MCP arguments); invalid -> 422 with the fields that are wrong."""
    try:
        return model.model_validate(data)
    except ValidationError as e:
        errs = "; ".join(f"{'.'.join(str(x) for x in err['loc']) or 'value'}: {err['msg']}" for err in e.errors())
        raise ServiceError(422, f"{what}{errs}")


_platform_info: dict | None = None
_platform_info_at = 0.0
PLATFORM_ERROR_TTL = 30.0  # s; a repaired pipeline shows up without a server restart


def platform_info() -> dict:
    global _platform_info, _platform_info_at
    stale = _platform_info is not None and "error" in _platform_info and \
        time.time() - _platform_info_at > PLATFORM_ERROR_TTL
    if _platform_info is None or stale:
        _platform_info_at = time.time()
        try:
            r = subprocess.run([settings.transcribe_cmd, "--platform-info"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=120)
            _platform_info = json.loads(r.stdout) if r.returncode == 0 else {"error": r.stderr.strip()[-300:]}
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            _platform_info = {"error": f"pipeline not available: {e}"}
    return _platform_info


_PATH_HINT = ("The file must exist on the server machine, inside RT_ALLOWED_DIRS as the server sees it. "
              "If the server runs in a container or on another machine, upload the file with multipart "
              "POST /jobs, or map client folders to server folders with RT_PATH_MAP "
              "(client_prefix=server_prefix;...).")


def _client_paths(obj):
    """Transcript json: its `source` (a server path) in the client's view (RT_PATH_MAP)."""
    if settings.path_map and isinstance(obj, dict) and isinstance(obj.get("source"), str):
        obj["source"] = settings.path_map.to_client(obj["source"])
    return obj


def _server_file(path: str) -> Path:
    """A client's path of a file on the server machine: RT_PATH_MAP, then the RT_ALLOWED_DIRS check."""
    # RT_PATH_MAP first (client view -> server view); the result is checked like any path
    mapped = settings.path_map.to_server(path)
    if not Path(mapped).expanduser().is_absolute():
        raise ServiceError(422, "path must be absolute (a path on the server machine)")
    p = Path(mapped).expanduser().resolve()
    shown = mapped if mapped == path else f"{mapped} (mapped from {path})"
    # allow-list first: do not reveal whether files outside it exist
    if not any(p.is_relative_to(d) for d in settings.allowed_dirs):
        raise ServiceError(403, f"path outside RT_ALLOWED_DIRS: {shown}. {_PATH_HINT}")
    if not p.is_file():
        raise ServiceError(404, f"file not found on the server machine: {shown}. {_PATH_HINT}")
    return p


def _terms(text: str | bytes | None = None, path: str | None = None) -> str | None:
    """Terms of a new job or rerun, checked (None: none given; "" = none wanted)."""
    if path:
        p = _server_file(path)
        if p.stat().st_size > job_terms.MAX_BYTES:
            raise ServiceError(422, f"terms: at most {job_terms.MAX_BYTES // 1024} KB")
        text = p.read_bytes()
    if text is None:
        return None
    try:
        return job_terms.clean(text)
    except job_terms.TermsError as e:
        raise ServiceError(422, str(e))


def _check_mode(mode: str | None) -> None:
    if mode == "model" and settings.remote:
        raise ServiceError(422, "mode 'model' needs the local pipeline; this server runs it on Modal (headless only)")


def _safe_name(name: str) -> str:
    name = Path(name.replace("\\", "/")).name
    name = re.sub(r"[^\w.\- ]", "_", name).lstrip(". ")  # no '..', no hidden files
    stem, dot, ext = name.rpartition(".")
    if dot and len(ext) <= 10:
        return (stem[:150] + "." + ext) if stem else "input." + ext
    return name[:160] or "input"


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ServiceError(404, f"{p.name} not found in the job output")


PAGE_CHARS = 40_000  # ~13k tokens of Cyrillic: well under an MCP client's usual 25k-token reply limit
PAGE_MAX = 2000  # utterances in one page


def _split_entries(text: str, format: str) -> tuple[str, list[str]]:
    """(header, one entry per utterance) of a rendered transcript (pipeline outputs.py)."""
    if format == "md":  # "# title", "_meta_", then a "**[hh:mm:ss] ..." block per utterance
        parts = re.split(r"\n+(?=\*\*\[)", text.strip("\n"))
        if parts and not parts[0].startswith("**["):
            return parts[0].strip("\n"), parts[1:]
        return "", parts if parts != [""] else []
    if format == "srt":  # numbered cues, a blank line between
        return "", [b for b in re.split(r"\n\s*\n", text.strip("\n")) if b.strip()]
    return "", [line for line in text.splitlines() if line.strip()]  # txt: a line per utterance


def paginate(v: dict | str, format: str, offset: int = 0, limit: int | None = None,
             max_chars: int = PAGE_CHARS) -> dict:
    """A part of a transcript (json as dict, other formats as text), whole utterances from
    `offset`: at most `limit` of them and, when more than one, at most ~max_chars characters.
    -> {format, total, offset, count, next_offset (None at the end), text | meta + utterances}."""
    if format == "json":
        entries, header = v.get("utterances", []), {k: x for k, x in v.items() if k != "utterances"}
    else:
        header, entries = _split_entries(v, format)
    offset = max(offset, 0)
    limit = PAGE_MAX if limit is None else min(max(limit, 1), PAGE_MAX)
    page, size = [], 0
    for e in entries[offset:offset + limit]:
        n = len(json.dumps(e, ensure_ascii=False)) if format == "json" else len(e) + 1
        if page and size + n > max_chars:
            break
        page.append(e)
        size += n
    end = offset + len(page)
    out = {"format": format, "total": len(entries), "offset": offset, "count": len(page),
           "next_offset": end if end < len(entries) else None}
    if format == "json":
        out["meta"] = header
        out["utterances"] = page
    else:
        sep = "\n\n" if format in ("md", "srt") else "\n"
        out["text"] = ((header + sep) if header and offset == 0 else "") + sep.join(page)
    return out


def _admin(p: Principal) -> None:
    if not p.admin:
        raise ServiceError(403, "only the server's admin can use /jobs")


class Jobs:
    """The /jobs operations. Synchronous (sqlite, files, apply-edits): async callers run them in a thread."""

    def __init__(self, store: JobStore, worker: Worker, recs: RecordingStore):
        self.store, self.worker, self.recs = store, worker, recs

    # ------------------------------------------------------------------ helpers
    def _job(self, jid: str) -> dict:
        job = self.store.get(jid)
        if not job:
            raise ServiceError(404, f"job {jid} not found")
        return job

    @staticmethod
    def _done(job: dict) -> Path:
        if job["status"] != "done":
            raise ServiceError(409, f"job is {job['status']}")
        return Path(job["out_dir"])

    # ------------------------------------------------------------------ operations
    def health(self) -> dict:
        return {"status": "ok", "version": __version__, "pipeline": platform_info(),
                "queued": sum(1 for j in self.store.list(500) if j["status"] == "queued"),
                "running": self.worker.current[0] if self.worker.current else None, "auth": bool(settings.api_key),
                "editor": {"models": list(settings.editors), "usd_this_month": round(self.recs.editor_spend(), 4)}}

    def create_upload(self, p: Principal, src: IO[bytes], filename: str, opts: JobOptions,
                      terms: bytes | None = None) -> dict:
        _admin(p)
        _check_mode(opts.mode)
        words = _terms(terms if terms is not None else opts.terms)
        words = settings.default_terms if words is None else words  # "terms": "" = none
        name = _safe_name(filename or "input")
        jid = uuid.uuid4().hex[:12]
        dst = settings.jobs_dir / jid / "input" / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(dst, "wb") as f:
                shutil.copyfileobj(src, f, length=1 << 20)
        except OSError as e:
            shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
            raise ServiceError(507 if e.errno == 28 else 400, f"cannot store upload: {e.strerror}")
        if dst.stat().st_size == 0:
            shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
            raise ServiceError(422, "empty file")
        job = self.store.create(dst, name, opts.model_dump(exclude_none=True, exclude={"terms"}), job_id=jid,
                                terms=words)
        self.worker.wake.set()
        return job_view(job, self.store)

    def create_from_path(self, p: Principal, req: PathJob) -> dict:
        _admin(p)
        _check_mode(req.options.mode)
        f = _server_file(req.path)
        words = _terms(req.options.terms, req.terms_path)
        words = settings.default_terms if words is None else words  # "terms": "" = none
        job = self.store.create(f, f.name, req.options.model_dump(exclude_none=True, exclude={"terms"}), terms=words)
        self.worker.wake.set()
        return job_view(job, self.store)

    def list(self, p: Principal, limit: int = 50) -> list[dict]:
        _admin(p)
        return [job_view(j, self.store) for j in self.store.list(min(max(limit, 1), 500))]

    def get(self, p: Principal, jid: str) -> dict:
        _admin(p)
        return job_view(self._job(jid), self.store)

    def cancel(self, p: Principal, jid: str, purge: bool = False) -> dict:
        _admin(p)
        job = self._job(jid)
        if job["status"] in ("queued", "running"):
            self.worker.cancel(jid)
        if purge:
            # the pipeline must be gone before its folder is removed
            if not self.worker.wait_released(jid):
                raise ServiceError(409, "job is still stopping, retry")
            with edit_lock(jid):
                shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
                self.store.delete(jid)
            return {"id": jid, "purged": True}
        return job_view(self.store.get(jid), self.store)

    def rerun(self, p: Principal, jid: str, req: Rerun) -> dict:
        _admin(p)
        job = self._job(jid)
        if job["status"] in ("queued", "running"):
            raise ServiceError(409, f"job is {job['status']}")
        opts = dict(job["options"])
        new_terms = req.terms if req.terms is not None else (req.options.terms if req.options else None)
        words = _terms(new_terms, req.terms_path)  # None: the job keeps its terms
        if req.options:  # only the fields the caller sent (so "mode": "headless" can switch back)
            opts.update(req.options.model_dump(exclude_unset=True, exclude={"terms"}))
            opts = {k: v for k, v in opts.items() if v is not None}
        _check_mode(opts.get("mode"))
        if req.prompt is not None:
            opts["prompt"] = req.prompt
        opts["no_mp3"] = True  # the mp3 already exists from the first run
        out = Path(job["out_dir"])
        drop_remote_call(out)  # a new run must not pick up the old call
        with edit_lock(jid):
            edits = sorted(out.glob("agent_edits*.json"))
            if edits:  # edits were for the previous ASR run; keep every generation
                gen = 1 + sum(1 for _ in out.glob("prev*_agent_edits.json"))
                for f in edits:
                    f.rename(f.with_name(f.name.replace("agent_edits", f"prev{gen}_agent_edits")))
            raw = out / "transcript_raw.json"  # belongs to the previous ASR run as well
            if raw.exists():
                raw.replace(out / "transcript_raw.prev.json")
            (out / "pipeline_status.json").unlink(missing_ok=True)  # stale stage of the last run
            if words is not None:
                job_terms.write_job(out.parent, words)
            editing.forget(out)
            # the job first: while it is "done", a recording without an edit state would be edited at once
            self.store.update(jid, status="queued", options=opts, error=None, started=None, finished=None,
                              returncode=None, queued_at=time.time())
            self.recs.edit_reset(jid)
        self.worker.wake.set()
        return job_view(self.store.get(jid), self.store)

    def transcript(self, p: Principal, jid: str, format: Literal["json", "md", "txt", "srt"] = "json",
                   raw: bool = False) -> dict | str:
        """json -> dict, other formats -> text."""
        _admin(p)
        out = self._done(self._job(jid))
        if raw:
            f = out / "transcript_raw.json"
            if not f.exists():
                f = out / "transcript.json"  # nothing applied yet: current == raw
            return _client_paths(json.loads(_read(f)))
        if format not in ("json", "md", "txt", "srt"):
            raise ServiceError(422, f"format: one of json, md, txt, srt (not {format!r})")
        text = _read(out / f"transcript.{format}")
        return _client_paths(json.loads(text)) if format == "json" else text

    def transcript_page(self, p: Principal, jid: str, format: Literal["json", "md", "txt", "srt"] = "md",
                        raw: bool = False, offset: int = 0, limit: int | None = None,
                        max_chars: int = PAGE_CHARS) -> dict:
        """A part of the transcript, whole utterances from `offset`: at most `limit` of them and, when
        more than one, at most ~max_chars characters. next_offset is None at the end."""
        _admin(p)
        if raw:
            format = "json"
        return {"job_id": jid, "raw": raw, **paginate(self.transcript(p, jid, format, raw), format, offset, limit,
                                                       max_chars)}

    def edit_request(self, p: Principal, jid: str) -> dict:
        _admin(p)
        out = self._done(self._job(jid))
        req = json.loads(_read(out / "edit_request.json"))
        req["apply"] = f"POST /jobs/{jid}/edits with the JSON array"
        conf, terms, unclear = out / "edit_confidence.tsv", out / "edit_terms.txt", out / "edit_unclear.tsv"
        return {"request": req, "rules": _read(out / "edit_rules.md"), "input_tsv": _read(out / "edit_input.tsv"),
                # raw index<TAB>low-confidence words of the raw ASR line, "word(p) ..."; "" = none / no scores
                "low_confidence": _read(conf) if conf.exists() else "",
                # the job's domain terms, right spelling ("Term = how it is said"); "" = none
                "terms": _read(terms) if terms.exists() else "",
                # raw index<TAB>fragment the recogniser could not make out; "" = none
                "unclear": _read(unclear) if unclear.exists() else ""}

    def apply_edits(self, p: Principal, jid: str, edits: list[Edit]) -> dict:
        _admin(p)
        if not 1 <= len(edits) <= MAX_EDITS:
            raise ServiceError(422, f"edits: 1 to {MAX_EDITS} lines in one batch")
        # one batch at a time per job: apply-edits rewrites transcript.* and agent_edits.json
        with edit_lock(jid):
            out = self._done(self._job(jid))
            return self._apply_batch(out, edits)

    @staticmethod
    def _apply_batch(out: Path, edits: list[Edit]) -> dict:
        n = len(list(out.glob("agent_edits_*.json"))) + 1
        batch = out / f"agent_edits_{n:03d}.json"
        rows = [e.model_dump(exclude_none=True) for e in edits]
        batch.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            r = subprocess.run([settings.apply_cmd, str(out), str(batch)], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            batch.unlink(missing_ok=True)
            raise ServiceError(503, f"apply-edits failed to run: {e}")
        if r.returncode != 0:
            batch.unlink(missing_ok=True)
            raise ServiceError(422, (r.stderr or r.stdout).strip()[-500:])
        allp = out / "agent_edits.json"
        prev = json.loads(allp.read_text(encoding="utf-8")) if allp.exists() else []
        tmp = allp.with_suffix(".tmp")
        tmp.write_text(json.dumps(prev + rows, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(allp)
        tr = json.loads((out / "transcript.json").read_text(encoding="utf-8"))
        return {"applied": len(edits), "batch": batch.name, "utterances": len(tr["utterances"]),
                "message": settings.path_map.to_client_text(r.stdout.strip())}

    def files(self, p: Principal, jid: str) -> list[dict]:
        _admin(p)
        out = Path(self._job(jid)["out_dir"])
        return [{"name": f.name, "bytes": f.stat().st_size} for f in sorted(out.iterdir()) if f.is_file()]

    def file(self, p: Principal, jid: str, name: str) -> Path:
        _admin(p)
        out = Path(self._job(jid)["out_dir"])
        f = (out / name).resolve()
        if f.parent != out.resolve() or not f.is_file():
            raise ServiceError(404, "no such file")
        return f

    def log(self, p: Principal, jid: str, tail: int = 80) -> str:
        _admin(p)
        f = Path(self._job(jid)["out_dir"]).parent / "pipeline.log"
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines() if f.exists() else []
        return settings.path_map.to_client_text("\n".join(lines[-tail:]))
