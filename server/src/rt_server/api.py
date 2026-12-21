"""HTTP API (FastAPI). With RT_PUBLIC_URL, MCP for people's agents (OAuth) is mounted at /mcp/.

Endpoints (JSON unless noted; all except /health and the public routes, including /docs, need the API key when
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
                                          &page=true&offset=0&limit=N: a part, whole utterances (JSON)
  GET    /jobs/{id}/edit-request          rules + input lines + output format for a final agent
  POST   /jobs/{id}/edits                 [{"i": N, "text": "...", "lang"?}] -> applied, re-rendered
  GET    /jobs/{id}/files                 output file list
  GET    /jobs/{id}/files/{name}          download one output file
  GET    /jobs/{id}/log?tail=80           pipeline log (text)
"""

from __future__ import annotations

import contextlib
import hmac
import time
from typing import Literal

from fastapi import Body, FastAPI, File, Form, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from . import __version__
from .config import settings
from .housekeeping import Housekeeper
from .editor import service as editing
from .jobs import JobStore, Worker
from .notify import Notifier
from .recordings import RecordingStore
from . import terms as job_terms
from .service import (ADMIN, MAX_EDITS, Edit, JobOptions, Jobs, PathJob, Rerun, ServiceError,  # noqa: F401
                      _client_paths, platform_info, validate)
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


# MCP login (oauth.py): public once RT_PUBLIC_URL is set
OAUTH_PATHS = ("/.well-known/oauth-authorization-server", "/authorize", "/token", "/register", "/revoke",
               "/oauth/login")
REGISTER_PER_HOUR = 20  # dynamic client registrations per client address
_registrations: dict[str, list[float]] = {}


# MCP session id -> the person who opened it: a session of the SDK is not bound to a login by itself
_mcp_sessions: dict[str, str] = {}
MAX_MCP_SESSIONS = 20_000


def _oauth_path(path: str) -> bool:
    return bool(settings.public_url) and (path in OAUTH_PATHS or path.startswith("/.well-known/oauth-protected-resource"))


def _mcp_path(path: str) -> bool:
    return path == "/mcp" or path.startswith("/mcp/")


def _too_many_registrations(ip: str) -> bool:
    now = time.time()
    seen = [t for t in _registrations.get(ip, []) if t > now - 3600]
    if len(_registrations) > 10_000:
        _registrations.clear()
    _registrations[ip] = seen + [now]
    return len(seen) >= REGISTER_PER_HOUR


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
        elif _oauth_path(path):
            if path == "/register" and scope.get("method") == "POST" and \
                    _too_many_registrations(h.get(settings.client_ip_header, "") if settings.client_ip_header else peer):
                resp = JSONResponse({"error": "temporarily_unavailable",
                                     "error_description": "too many registrations, try later"}, status_code=429)
            else:
                return await self._call(scope, _limited(receive, MAX_JSON), send)
        elif path.startswith("/uploads/") and settings.public_url:
            return await self.app(scope, receive, send)  # the one-time token in the path is the authorisation
        elif _mcp_path(path) and settings.public_url:
            return await self._mcp(scope, receive, send, h)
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

    async def _mcp(self, scope, receive, send, h):
        """/mcp/: only a person's agent, by an OAuth token of kind "mcp" (oauth.py), also from this
        machine: there is no local or admin MCP. The tools read the person from scope state."""
        token = _bearer(h)
        p = await run_in_threadpool(users.authenticate, token, "mcp") if token else None
        if p is None:
            from . import oauth
            www = f'Bearer resource_metadata="{oauth.resource_metadata_url()}"' + \
                (', error="invalid_token"' if token else "")
            detail = "log in first: connect the agent with your account from the bot"
            return await JSONResponse({"detail": detail}, status_code=401, headers={"WWW-Authenticate": www})(
                scope, receive, send)
        sid = h.get("mcp-session-id")
        if sid and _mcp_sessions.get(sid, p.user) != p.user:  # another person's MCP session
            return await JSONResponse({"detail": "Session not found"}, status_code=404)(scope, receive, send)
        scope.setdefault("state", {})["principal"] = p
        if scope["path"] == "/mcp":  # clients drop the slash; the mount would answer 307 to http:// behind the proxy
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}

        async def snd(msg):
            if msg["type"] == "http.response.start" and not sid:  # a new session: remember whose
                for k, v in msg.get("headers", []):
                    if k.lower() == b"mcp-session-id":
                        if len(_mcp_sessions) >= MAX_MCP_SESSIONS:
                            _mcp_sessions.pop(next(iter(_mcp_sessions)))
                        _mcp_sessions[v.decode("latin-1")] = p.user
            await send(msg)
        return await self.app(scope, receive, snd)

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


def mount_uploads(app: FastAPI, people) -> None:
    """PUT /uploads/{token}: the one file of a one-time address an agent asked for (MCP
    create_upload). The token is the authorisation; it works once, for 15 minutes."""
    from .people import MAX_UPLOAD

    @app.put("/uploads/{token}", status_code=201, include_in_schema=False)
    async def put_upload(token: str, request: Request):
        up = await run_in_threadpool(people.take_upload, token)
        if up is None:
            raise ServiceError(404, "this upload address is unknown, used or expired: ask the agent for a new one")
        n = request.headers.get("content-length", "")
        rec = await run_in_threadpool(people.start_upload, up, int(n) if n.isdigit() else None)
        size, done = 0, False
        try:
            with open(people.upload_path(rec), "wb") as f:
                async for part in request.stream():
                    size += len(part)
                    if size > MAX_UPLOAD:
                        raise ServiceError(413, f"the file is larger than {MAX_UPLOAD // (1024 * 1024)} MB")
                    await run_in_threadpool(f.write, part)
            done = True
        finally:
            if not done:
                await run_in_threadpool(people.drop_upload, rec)
        return await run_in_threadpool(people.finish_upload, up, rec)


def create_app(mount_mcp: bool = True) -> FastAPI:
    from mcp.server.transport_security import TransportSecuritySettings

    from .mcp_tools import mcp

    editor = housekeeper.editor = editing.build(store, recs, housekeeper.wake.set)
    recs.editing = editor is not None
    # MCP only for people's agents, so only with the login (RT_PUBLIC_URL). They come by the public
    # Host: the Guard checks Host and Origin for all routes
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/", host=settings.host,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    ) if mount_mcp and settings.public_url else None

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

    jobs = Jobs(store, worker, recs)  # the /jobs operations

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, e: ServiceError):
        return JSONResponse({"detail": e.detail}, status_code=e.status)

    @app.get("/health")
    def health():
        return jobs.health()

    @app.post("/jobs", dependencies=dep, status_code=201)
    def create_upload(file: UploadFile = File(...), options: str = Form("{}"), terms: UploadFile | None = File(None)):
        try:
            opts = JobOptions.model_validate_json(options or "{}")
        except ValueError as e:
            raise ServiceError(422, f"options: {e}")
        words = terms.file.read(job_terms.MAX_BYTES + 1) if terms is not None else None
        return jobs.create_upload(ADMIN, file.file, file.filename or "input", opts, words)

    @app.post("/jobs/from-path", dependencies=dep, status_code=201)
    def create_from_path(req: PathJob):
        return jobs.create_from_path(ADMIN, req)

    @app.get("/jobs", dependencies=dep)
    def list_jobs(limit: int = Query(50, ge=1, le=500)):
        return jobs.list(ADMIN, limit)

    @app.get("/jobs/{jid}", dependencies=dep)
    def get_job(jid: str):
        return jobs.get(ADMIN, jid)

    @app.delete("/jobs/{jid}", dependencies=dep)
    def cancel_job(jid: str, purge: bool = False):
        return jobs.cancel(ADMIN, jid, purge)

    @app.post("/jobs/{jid}/rerun", dependencies=dep)
    def rerun(jid: str, req: Rerun):
        return jobs.rerun(ADMIN, jid, req)

    @app.get("/jobs/{jid}/transcript", dependencies=dep)
    def transcript(jid: str, format: Literal["json", "md", "txt", "srt"] = "json", raw: bool = False,
                   page: bool = False, offset: int = Query(0, ge=0), limit: int | None = Query(None, ge=1)):
        if page:  # a part, whole utterances (JSON): what MCP reads
            return jobs.transcript_page(ADMIN, jid, format, raw, offset, limit)
        v = jobs.transcript(ADMIN, jid, format, raw)
        return v if isinstance(v, dict) else PlainTextResponse(v)

    @app.get("/jobs/{jid}/edit-request", dependencies=dep)
    def edit_request(jid: str):
        return jobs.edit_request(ADMIN, jid)

    @app.post("/jobs/{jid}/edits", dependencies=dep)
    def post_edits(jid: str, edits: list[Edit] = Body(..., min_length=1, max_length=MAX_EDITS)):
        return jobs.apply_edits(ADMIN, jid, edits)

    @app.get("/jobs/{jid}/files", dependencies=dep)
    def files(jid: str):
        return jobs.files(ADMIN, jid)

    @app.get("/jobs/{jid}/files/{name}", dependencies=dep)
    def file(jid: str, name: str):
        return FileResponse(jobs.file(ADMIN, jid, name))

    @app.get("/jobs/{jid}/log", dependencies=dep)
    def log(jid: str, tail: int = Query(80, ge=1, le=5000)):
        return PlainTextResponse(jobs.log(ADMIN, jid, tail))

    from .public_api import mount
    mount(app, users, recs, store, worker, housekeeper.wake, notifier)
    if settings.bot_key:
        from . import bot_api
        recs.events_on = True
        bot_api.mount(app, users, recs, store, worker, housekeeper.wake)

    if mcp_app is not None:
        from . import mcp_tools, oauth
        from .people import People
        people = People(users, recs, store, worker, housekeeper.wake, jobs)
        mcp_tools.bind(people)
        mount_uploads(app, people)
        from .public_api import client_ip
        oauth.mount(app, users, client_ip)
    if mcp_app is not None:
        app.mount("/mcp", mcp_app)
    return app
