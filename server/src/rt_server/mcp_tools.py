"""MCP tools for rt-transcriptor: the agent of a person who logged in with the account from the
Telegram bot (OAuth, oauth.py; design: docs/design/mcp.md).

Served only by rt-server at /mcp/ (streamable HTTP) and only when RT_PUBLIC_URL is set. There is
no local or admin MCP: on the server's own machine the skill and scripts use the HTTP API (/jobs).
Every call acts as the person the Guard found in the request's token; the tools read their
recordings through the same functions as the HTTP routes."""

from __future__ import annotations

from typing import Any, Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict

from . import __version__
from .config import settings
from .recordings import RecError, RecordingStore
from .users import Principal

INSTRUCTIONS = """Transcripts of the person's recorded calls and meetings (Ukrainian, Russian,
English): the recordings they made with the rt-transcriptor browser extension or sent to its
Telegram bot. You work on behalf of the person who logged in; whoami tells who that is. Every
recording has a short code (e.g. K7Q2MX) that the bot shows next to it: when the person gives you
one, use it to find the recording."""

mcp = MCPServer(name="rt-transcriptor", instructions=INSTRUCTIONS, version=__version__)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

_recs: RecordingStore | None = None  # bound by create_app
_jobs: Any = None


def bind(recs: RecordingStore | None, jobs) -> None:
    global _recs, _jobs
    _recs, _jobs = recs, jobs


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")  # the server may add fields; clients must ignore them


class Me(_Open):
    user: str  # the account's login (email)
    role: Literal["user", "admin"]


def _principal(ctx: Context | None) -> Principal:
    """The caller: the Guard put the person whose agent logged in into the request's state. No
    request (an in-process client) or no person: refused, there is no anonymous or local MCP."""
    try:
        req = ctx.request_context.request if ctx is not None else None
    except ValueError:  # no request context at all
        req = None
    p = (req.scope.get("state") or {}).get("principal") if req is not None else None
    if p is None:
        raise ToolError("HTTP 401: not logged in (connect the agent with your account from the bot)")
    return p


class Recording(_Open):
    code: str  # the short code the bot shows
    title: str | None = None
    status: str  # receiving, assembling, uploading, queued, transcribing, editing, done, failed, ...
    origin: str | None = None  # extension, upload (sent to the bot), shared
    platform: str | None = None  # meet, zoom, teams, other
    shared_by: str | None = None  # a copy: who shared it with this person
    created: float  # Unix seconds
    duration: float | None = None  # seconds of audio
    expires_at: float | None = None  # deleted then (the server's retention)


def _recording(p: Principal, code: str) -> dict:
    try:
        rec = _recs.by_code(code, p.user)
    except RecError as e:
        raise ToolError(f"HTTP {e.status}: no recording with the code {code!r} in this account") from e
    job = _jobs.get(rec["job_id"]) if rec["job_id"] else None
    ended = _recs.ended(rec, job)
    return {**{k: rec[k] for k in ("code", "title", "origin", "platform", "shared_by", "created", "duration")},
            "status": _recs.state(rec, job),
            "expires_at": ended + settings.retention_days * 86400 if ended and settings.retention_days > 0 else None}


@mcp.tool(annotations=ToolAnnotations(title="Find a recording by its code", **READ.model_dump(exclude_none=True)))
async def get_recording(code: str, ctx: Context) -> Recording:
    """One of the person's recordings by its short code (6 letters and digits, e.g. K7Q2MX; the
    Telegram bot shows it next to every recording; case, '#' and '-' do not matter): title, status,
    when it was made, length, and when the server deletes it."""
    p = _principal(ctx)
    if _recs is None:
        raise ToolError("HTTP 503: recordings are not available on this server")
    return Recording.model_validate(await anyio.to_thread.run_sync(_recording, p, code))


@mcp.tool(annotations=ToolAnnotations(title="Who am I", **READ.model_dump(exclude_none=True)))
async def whoami(ctx: Context) -> Me:
    """The account this agent works for: the person who logged in with the account from the
    Telegram bot."""
    p = _principal(ctx)
    return Me(user=p.user, role=p.role)


@mcp.tool(annotations=ToolAnnotations(title="Server info", **READ.model_dump(exclude_none=True)))
async def platform_info(ctx: Context) -> dict[str, str]:
    """The server's status and version."""
    _principal(ctx)
    return {"status": "ok", "version": __version__}
