"""HTTP API (FastAPI). MCP (streamable HTTP) is mounted at /mcp/.

Endpoints (JSON unless noted; all except /health, including /mcp/ and /docs, need the API key when
RT_API_KEY is set). Every request must carry a loopback Host (or one listed in RT_ALLOWED_HOSTS) and
no foreign Origin: this blocks DNS-rebinding and cross-site requests from web pages.
  GET    /health                          server + pipeline platform info, queue length (no key needed)
  POST   /jobs                            multipart: file=<audio/video>, options=<JSON string>, terms?=<text file>
  POST   /jobs/from-path                  {"path": "/abs/file.mov", "terms_path"?: "...", "options": {...}}
                                          (server paths; RT_PATH_MAP). options.terms: the terms as text
  GET    /jobs?limit=50                   recent jobs
  GET    /jobs/{id}                       status, live stage, result manifest
  DELETE /jobs/{id}?purge=false           cancel (and with purge=true delete files + record)
  POST   /jobs/{id}/rerun                 {"prompt"?, "terms"?, "terms_path"?, "options"?} same input, same folder,
                                          same terms unless new ones are given ("terms": "" drops them)
  GET    /jobs/{id}/transcript?format=json|md|txt|srt&raw=false
  GET    /jobs/{id}/edit-request          rules + input lines + output format for a final agent
  POST   /jobs/{id}/edits                 [{"i": N, "text": "...", "lang"?}] -> applied, re-rendered
  GET    /jobs/{id}/files                 output file list
  GET    /jobs/{id}/files/{name}          download one output file
  GET    /jobs/{id}/log?tail=80           pipeline log (text)
"""

from __future__ import annotations

import contextlib
import hmac
import json
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import Body, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import __version__
from .config import settings
from .housekeeping import Housekeeper
from .editor import service as editing
from .jobs import JobStore, Worker, drop_remote_call, edit_lock as _edit_lock, job_view
from .notify import Notifier
from .recordings import RecordingStore
from . import terms as job_terms
from .users import Principal, UserStore

store = JobStore(settings.db_path)
worker = Worker(store)
users = UserStore(settings.users_db_path)
recs = RecordingStore(settings.db_path, settings.recordings_dir)
notifier = Notifier()
housekeeper = Housekeeper(store, worker, recs, users, notifier)

# public part (recorder extension, Telegram bot, web front): reachable through the reverse proxy
PUBLIC_PATHS = ("/auth/login", "/auth/refresh")
EXTENSION_SCHEMES = ("chrome-extension://", "moz-extension://")
# any of these = the request came through a proxy, so possibly from the internet
PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "via",
                 "cf-connecting-ip")
MAX_JSON = 64 * 1024  # request body of the public routes, except packets (2 MB, checked by the route)


def _user_path(path: str) -> bool:
    return path in PUBLIC_PATHS or path in ("/me", "/auth/logout", "/me/terms") or path == "/recordings" \
        or path.startswith(("/recordings/", "/me/terms/"))


class _BodyTooLarge(Exception):
    pass


def _limited(receive, limit: int):
    """ASGI receive that stops after `limit` body bytes (chunked bodies have no Content-Length)."""
    seen = 0

    async def wrapped():
        nonlocal seen
        msg = await receive()
        seen += len(msg.get("body", b""))
        if seen > limit:
            raise _BodyTooLarge
        return msg
    return wrapped


def _bearer(headers: dict[str, str]) -> str:
    scheme, _, cred = headers.get("authorization", "").partition(" ")
    return cred.strip() if scheme.lower() == "bearer" else ""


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


def _host_of(value: str) -> str:
    """'example.com:8765' -> 'example.com', '[::1]:8765' -> '[::1]', 'http://h:1' -> 'h'."""
    value = value.split("://", 1)[-1].split("/", 1)[0].strip().lower()
    if value.startswith("["):
        return value[: value.find("]") + 1]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def _key_ok(headers: dict[str, str]) -> bool:
    if not settings.api_key:
        return True
    token = headers.get("x-api-key")
    if token is None:
        scheme, _, cred = headers.get("authorization", "").partition(" ")
        token = cred.strip() if scheme.lower() == "bearer" else ""
    return hmac.compare_digest(token.encode(), settings.api_key.encode())


class Guard:
    """ASGI guard in front of everything (REST, /docs and the mounted MCP app):
    Host allow-list + foreign-Origin rejection (DNS rebinding / CSRF) and authentication.

    Two kinds of callers:
    - admin/local (MCP, skill, scripts): RT_API_KEY (if set), and never through the reverse
      proxy: a request carrying a proxy header (X-Forwarded-For, Via, ...) may reach only the
      public routes;
    - users (extension, bot, front): the public routes (/auth/*, /me, /recordings*) with a
      session token from /auth/login. Browser-extension origins are accepted on these routes
      (no cookies are used, so this opens no CSRF), but always need a token: any extension in the
      owner's browser can send such an origin, so it is never taken for the local admin."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        path = scope["path"]
        allowed = settings.allowed_hosts
        any_host = "*" in allowed
        userish = _user_path(path)
        peer = (scope.get("client") or ("",))[0]
        via_proxy = any(k in h for k in PROXY_HEADERS)
        if path.startswith("/bot/"):  # the Telegram bot: private network or this machine only
            ok = settings.bot_key and not via_proxy and not h.get("origin") and \
                hmac.compare_digest(h.get("x-rt-bot-key", "").encode(), settings.bot_key.encode())
            if not ok:
                return await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            if path != "/bot/files":
                receive = _limited(receive, MAX_JSON)
            return await self._call(scope, receive, send)
        proxied = via_proxy or \
            (bool(settings.client_ip_header) and peer not in ("127.0.0.1", "::1"))
        origin = h.get("origin")
        ext = origin is not None and origin.startswith(EXTENSION_SCHEMES)
        if userish and "/chunks/" not in path:  # JSON only; packets have their own limit
            receive = _limited(receive, MAX_JSON)
        origin_ok = origin is None or (origin != "null" and (
            any_host or _host_of(origin) in allowed or (userish and ext)))
        if not any_host and _host_of(h.get("host", "")) not in allowed:
            resp = JSONResponse({"detail": "Host not allowed"}, status_code=421)
        elif not origin_ok:
            resp = JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        elif proxied and path == "/health" and settings.client_ip_header:
            resp = JSONResponse({"status": "ok"})  # for the platform's health check: no details
        elif proxied and not userish:
            resp = JSONResponse({"detail": "Not Found"}, status_code=404)  # admin routes are not public
        elif path == "/health":
            return await self.app(scope, receive, send)
        elif path in PUBLIC_PATHS:
            return await self._call(scope, receive, send)
        elif userish:
            token = _bearer(h)
            p = await run_in_threadpool(users.authenticate, token) if token else None
            if p is None and not proxied and not ext and (not token or settings.api_key) and _key_ok(h):
                p = Principal("admin", "admin")  # local admin: RT_API_KEY, or no key configured
            if p is None:
                resp = JSONResponse({"detail": "log in first (missing, invalid or expired token)"},
                                    status_code=401, headers={"WWW-Authenticate": "Bearer"})
            else:
                scope.setdefault("state", {})["principal"] = p
                return await self._call(scope, receive, send)
        elif not _key_ok(h):
            resp = JSONResponse({"detail": "invalid or missing API key"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        else:
            return await self.app(scope, receive, send)
        await resp(scope, receive, send)

    async def _call(self, scope, receive, send):
        """The app, for a public route: too large a body -> 413 (FastAPI alone would answer 400)."""
        too_large, started = False, False

        async def rcv():
            nonlocal too_large
            try:
                return await receive()
            except _BodyTooLarge:
                too_large = True
                raise

        async def snd(msg):
            nonlocal started
            if too_large and not started:
                return  # replaced by the 413 below
            started = True
            await send(msg)

        try:
            await self.app(scope, rcv, snd)
        except _BodyTooLarge:
            pass
        if too_large and not started:
            await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)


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
            r = subprocess.run([settings.transcribe_cmd, "--platform-info"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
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
        raise HTTPException(422, "path must be absolute (a path on the server machine)")
    p = Path(mapped).expanduser().resolve()
    shown = mapped if mapped == path else f"{mapped} (mapped from {path})"
    # allow-list first: do not reveal whether files outside it exist
    if not any(p.is_relative_to(d) for d in settings.allowed_dirs):
        raise HTTPException(403, f"path outside RT_ALLOWED_DIRS: {shown}. {_PATH_HINT}")
    if not p.is_file():
        raise HTTPException(404, f"file not found on the server machine: {shown}. {_PATH_HINT}")
    return p


def _terms(text: str | bytes | None = None, path: str | None = None) -> str | None:
    """Terms of a new job or rerun, checked (None: none given; "" = none wanted)."""
    if path:
        p = _server_file(path)
        if p.stat().st_size > job_terms.MAX_BYTES:
            raise HTTPException(422, f"terms: at most {job_terms.MAX_BYTES // 1024} KB")
        text = p.read_bytes()
    if text is None:
        return None
    try:
        return job_terms.clean(text)
    except job_terms.TermsError as e:
        raise HTTPException(422, str(e))


def _job(jid: str) -> dict:
    job = store.get(jid)
    if not job:
        raise HTTPException(404, f"job {jid} not found")
    return job


def _out(job: dict) -> Path:
    return Path(job["out_dir"])


def _require_done(job: dict) -> Path:
    if job["status"] != "done":
        raise HTTPException(409, f"job is {job['status']}")
    return _out(job)


def _check_mode(mode: str | None) -> None:
    if mode == "model" and settings.remote:
        raise HTTPException(422, "mode 'model' needs the local pipeline; this server runs it on Modal (headless only)")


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
        raise HTTPException(404, f"{p.name} not found in the job output")


def create_app(mount_mcp: bool = True) -> FastAPI:
    from .mcp_tools import mcp

    editor = housekeeper.editor = editing.build(store, recs, housekeeper.wake.set)
    recs.editing = editor is not None
    mcp_app = mcp.streamable_http_app(streamable_http_path="/", host=settings.host) if mount_mcp else None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        for d in (settings.recordings_dir, settings.jobs_dir):  # private talks: owner only
            d.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                d.chmod(0o700)
        if not worker.is_alive():
            worker.start()
        if not housekeeper.is_alive():
            housekeeper.start()
        if editor is not None and not editor.is_alive():
            editor.start()
        if mcp_app is not None:
            async with mcp.session_manager.run():
                yield
        else:
            yield
        housekeeper.stop_evt.set()
        housekeeper.wake.set()
        if editor is not None:
            editor.shutdown()
        worker.shutdown()

    app = FastAPI(title="rt-transcriptor", version=__version__, lifespan=lifespan,
                  description="Local speaker-separated transcription (uk/ru/en). See skill/ for the agent guide.")
    app.add_middleware(Guard)
    dep: list = []  # auth is enforced by Guard for every route and for /mcp/

    @app.get("/health")
    def health():
        return {"status": "ok", "version": __version__, "pipeline": platform_info(),
                "queued": sum(1 for j in store.list(500) if j["status"] == "queued"),
                "running": worker.current[0] if worker.current else None, "auth": bool(settings.api_key),
                "editor": {"models": list(settings.editors), "usd_this_month": round(recs.editor_spend(), 4)}}

    @app.post("/jobs", dependencies=dep, status_code=201)
    def create_upload(file: UploadFile = File(...), options: str = Form("{}"), terms: UploadFile | None = File(None)):
        try:
            opts = JobOptions.model_validate_json(options or "{}")
        except ValueError as e:
            raise HTTPException(422, f"options: {e}")
        _check_mode(opts.mode)
        words = _terms(terms.file.read(job_terms.MAX_BYTES + 1) if terms is not None else opts.terms)
        words = settings.default_terms if words is None else words  # "terms": "" = none
        name = _safe_name(file.filename or "input")
        jid = uuid.uuid4().hex[:12]
        dst = settings.jobs_dir / jid / "input" / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(dst, "wb") as f:
                shutil.copyfileobj(file.file, f, length=1 << 20)
        except OSError as e:
            shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
            raise HTTPException(507 if e.errno == 28 else 400, f"cannot store upload: {e.strerror}")
        if dst.stat().st_size == 0:
            shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
            raise HTTPException(422, "empty file")
        job = store.create(dst, name, opts.model_dump(exclude_none=True, exclude={"terms"}), job_id=jid, terms=words)
        worker.wake.set()
        return job_view(job, store)

    @app.post("/jobs/from-path", dependencies=dep, status_code=201)
    def create_from_path(req: PathJob):
        _check_mode(req.options.mode)
        p = _server_file(req.path)
        words = _terms(req.options.terms, req.terms_path)
        words = settings.default_terms if words is None else words  # "terms": "" = none
        job = store.create(p, p.name, req.options.model_dump(exclude_none=True, exclude={"terms"}), terms=words)
        worker.wake.set()
        return job_view(job, store)

    @app.get("/jobs", dependencies=dep)
    def list_jobs(limit: int = Query(50, ge=1, le=500)):
        return [job_view(j, store) for j in store.list(limit)]

    @app.get("/jobs/{jid}", dependencies=dep)
    def get_job(jid: str):
        return job_view(_job(jid), store)

    @app.delete("/jobs/{jid}", dependencies=dep)
    def cancel_job(jid: str, purge: bool = False):
        job = _job(jid)
        if job["status"] in ("queued", "running"):
            worker.cancel(jid)
        if purge:
            # the pipeline must be gone before its folder is removed
            if not worker.wait_released(jid):
                raise HTTPException(409, "job is still stopping, retry")
            with _edit_lock(jid):
                shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
                store.delete(jid)
            return {"id": jid, "purged": True}
        return job_view(store.get(jid), store)

    @app.post("/jobs/{jid}/rerun", dependencies=dep)
    def rerun(jid: str, req: Rerun):
        job = _job(jid)
        if job["status"] in ("queued", "running"):
            raise HTTPException(409, f"job is {job['status']}")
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
        out = _out(job)
        drop_remote_call(out)  # a new run must not pick up the old call
        with _edit_lock(jid):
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
            store.update(jid, status="queued", options=opts, error=None, started=None, finished=None, returncode=None,
                         queued_at=time.time())
            recs.edit_reset(jid)
        worker.wake.set()
        return job_view(store.get(jid), store)

    @app.get("/jobs/{jid}/transcript", dependencies=dep)
    def transcript(jid: str, format: Literal["json", "md", "txt", "srt"] = "json", raw: bool = False):
        out = _require_done(_job(jid))
        if raw:
            p = out / "transcript_raw.json"
            if not p.exists():
                p = out / "transcript.json"  # nothing applied yet: current == raw
            return _client_paths(json.loads(_read(p)))
        p = out / f"transcript.{format}"
        if format == "json":
            return _client_paths(json.loads(_read(p)))
        return PlainTextResponse(_read(p))

    @app.get("/jobs/{jid}/edit-request", dependencies=dep)
    def edit_request(jid: str):
        out = _require_done(_job(jid))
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

    @app.post("/jobs/{jid}/edits", dependencies=dep)
    def post_edits(jid: str, edits: list[Edit] = Body(..., min_length=1, max_length=5000)):
        # one batch at a time per job: apply-edits rewrites transcript.* and agent_edits.json
        with _edit_lock(jid):
            out = _require_done(_job(jid))
            return _apply_batch(out, edits)

    def _apply_batch(out: Path, edits: list[Edit]) -> dict:
        n = len(list(out.glob("agent_edits_*.json"))) + 1
        batch = out / f"agent_edits_{n:03d}.json"
        batch.write_text(json.dumps([e.model_dump(exclude_none=True) for e in edits], ensure_ascii=False, indent=1),
                         encoding="utf-8")
        try:
            r = subprocess.run([settings.apply_cmd, str(out), str(batch)], capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            batch.unlink(missing_ok=True)
            raise HTTPException(503, f"apply-edits failed to run: {e}")
        if r.returncode != 0:
            batch.unlink(missing_ok=True)
            raise HTTPException(422, (r.stderr or r.stdout).strip()[-500:])
        allp = out / "agent_edits.json"
        prev = json.loads(allp.read_text(encoding="utf-8")) if allp.exists() else []
        tmp = allp.with_suffix(".tmp")
        tmp.write_text(json.dumps(prev + [e.model_dump(exclude_none=True) for e in edits], ensure_ascii=False,
                                  indent=1), encoding="utf-8")
        tmp.replace(allp)
        tr = json.loads((out / "transcript.json").read_text(encoding="utf-8"))
        return {"applied": len(edits), "batch": batch.name, "utterances": len(tr["utterances"]),
                "message": settings.path_map.to_client_text(r.stdout.strip())}

    @app.get("/jobs/{jid}/files", dependencies=dep)
    def files(jid: str):
        out = _out(_job(jid))
        return [{"name": p.name, "bytes": p.stat().st_size} for p in sorted(out.iterdir()) if p.is_file()]

    @app.get("/jobs/{jid}/files/{name}", dependencies=dep)
    def file(jid: str, name: str):
        out = _out(_job(jid))
        p = (out / name).resolve()
        if p.parent != out.resolve() or not p.is_file():
            raise HTTPException(404, "no such file")
        return FileResponse(p)

    @app.get("/jobs/{jid}/log", dependencies=dep)
    def log(jid: str, tail: int = Query(80, ge=1, le=5000)):
        p = _out(_job(jid)).parent / "pipeline.log"
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines() if p.exists() else []
        return PlainTextResponse(settings.path_map.to_client_text("\n".join(lines[-tail:])))

    from .public_api import mount
    mount(app, users, recs, store, worker, housekeeper.wake, notifier)
    if settings.bot_key:
        from . import bot_api
        recs.events_on = True
        bot_api.mount(app, users, recs, store, worker, housekeeper.wake)

    if mcp_app is not None:
        app.mount("/mcp", mcp_app)
    return app
