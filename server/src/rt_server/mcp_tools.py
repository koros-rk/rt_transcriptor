"""MCP tools for rt-transcriptor: the agent of a person who logged in with the account from the
Telegram bot (OAuth, oauth.py; design: docs/design/mcp.md).

Served only by rt-server at /mcp/ (streamable HTTP) and only when RT_PUBLIC_URL is set. There is
no local or admin MCP: on the server's own machine the skill and scripts use the HTTP API (/jobs).
Every call acts as the person the Guard found in the request's token, through people.People:
only that person's recordings and terms lists, addressed by the short code the bot shows."""

from __future__ import annotations

import asyncio
import functools
import time
from typing import Any, Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict

from . import __version__
from .service import ServiceError
from .users import Principal

INSTRUCTIONS = """Transcripts of the person's recorded calls and meetings (Ukrainian, Russian,
English, code-switching, English IT terms), with speakers separated. You work on behalf of the
person who logged in with their account from the rt-transcriptor Telegram bot (whoami tells who).
Their recordings come from the browser extension, from files sent to the bot, or from files you
upload (create_upload, then PUT the file with curl). Every recording has a short code (e.g. K7Q2MX)
that the bot shows next to it: when the person gives you one, use it. A transcript is ready when
the recording's status is "done" (the server may first correct the text: status "editing"); then
read it with get_transcript page by page, following next_offset until it is null. Names, products
and jargon go into the person's terms lists (put_terms), which new recordings and rerun use."""

mcp = MCPServer(name="rt-transcriptor", instructions=INSTRUCTIONS, version=__version__)

_people: Any = None  # people.People, bound by create_app


def bind(people) -> None:
    global _people
    _people = people


def _ann(title: str, read: bool = True, destructive: bool = False, idempotent: bool = True) -> ToolAnnotations:
    return ToolAnnotations(title=title, readOnlyHint=read, destructiveHint=None if read else destructive,
                           idempotentHint=None if read else idempotent, openWorldHint=False)


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")  # the server may add fields; clients must ignore them


class Quota(_Open):
    used_hours: float
    limit_hours: float  # 0 = no limit


class Me(_Open):
    user: str  # the account's login (email)
    role: Literal["user", "admin"]
    default_terms: str | None = None  # the terms list new recordings use
    quota: Quota | None = None  # hours of audio this month
    retention_days: float | None = None  # recordings are deleted this many days after they finish
    max_upload_mb: int | None = None


class Recording(_Open):
    code: str  # the short code the bot shows
    title: str | None = None
    status: str  # receiving, assembling, uploading, queued, transcribing, editing, done, failed, edit_failed, cancelled
    origin: str | None = None  # extension, upload, shared (a copy somebody shared: read and delete only)
    platform: str | None = None  # meet, zoom, other
    shared_by: str | None = None
    created: float  # Unix seconds
    duration: float | None = None  # seconds of audio
    expires_at: float | None = None  # the server deletes it then
    queue_position: int | None = None  # queued: jobs ahead
    stage: str | None = None  # transcribing: extract, preprocess, diarize, asr, outputs
    error: str | None = None
    can_retry: bool | None = None
    speakers: int | None = None  # done
    languages: list[str] | None = None  # done


class RecordingList(_Open):
    items: list[Recording]
    total: int
    offset: int
    next_offset: int | None  # pass as offset for more; null = no more


class TranscriptPage(_Open):
    code: str
    format: Literal["md", "txt", "srt", "json"]
    total: int  # utterances in the transcript
    offset: int
    count: int  # utterances in this page
    next_offset: int | None  # pass as offset for the next page; null = this was the last one
    text: str | None = None  # md / txt / srt; the first md page starts with its title
    utterances: list[dict[str, Any]] | None = None  # json: [{speaker, start, end, lang, text}]
    meta: dict[str, Any] | None = None  # json: speakers, lang, duration_sec, ...


class Upload(_Open):
    upload_url: str  # PUT the file here, once, within 15 minutes
    expires_at: float
    max_bytes: int
    how: str


class TermsList(_Open):
    name: str
    terms: int  # how many terms
    bytes: int
    updated: float | None = None
    default: bool = False


class TermsLists(_Open):
    lists: list[TermsList]


class Done(_Open):
    deleted: bool | None = None
    code: str | None = None
    name: str | None = None
    default_terms: str | None = None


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


async def _do(ctx: Context | None, op: str, *args, **kw) -> Any:
    """A People operation as the caller, in a worker thread (sqlite, files)."""
    p = _principal(ctx)
    if _people is None:
        raise ToolError("HTTP 503: recordings are not available on this server")
    try:
        return await anyio.to_thread.run_sync(functools.partial(getattr(_people, op), p, *args, **kw))
    except ServiceError as e:
        raise ToolError(f"HTTP {e.status}: {e.detail}") from e


# ------------------------------------------------------------------ who
@mcp.tool(annotations=_ann("Who am I"))
async def whoami(ctx: Context) -> Me:
    """The account this agent works for (the person who logged in with the account from the
    Telegram bot): login, default terms list, hours used this month, how long recordings are kept,
    the largest file create_upload takes."""
    return Me.model_validate(await _do(ctx, "me"))


@mcp.tool(annotations=_ann("Server info"))
async def platform_info(ctx: Context) -> dict[str, str]:
    """The server's status and version."""
    _principal(ctx)
    return {"status": "ok", "version": __version__}


# ------------------------------------------------------------------ recordings
@mcp.tool(annotations=_ann("List recordings"))
async def list_recordings(ctx: Context, filter: Literal["all", "active", "shared"] = "all", offset: int = 0,
                          limit: int = 20) -> RecordingList:
    """The person's recordings, newest first: all, active (recording or being processed) or shared
    (copies other people shared with them). limit 1-100; follow next_offset for more."""
    return RecordingList.model_validate(await _do(ctx, "list", filter, offset, limit))


@mcp.tool(annotations=_ann("Find a recording by its code"))
async def get_recording(code: str, ctx: Context) -> Recording:
    """One of the person's recordings by its short code (6 letters and digits, e.g. K7Q2MX; the
    Telegram bot shows it next to every recording; case, '#' and '-' do not matter): title, status,
    when it was made, length, speakers and languages when done, when the server deletes it."""
    return Recording.model_validate(await _do(ctx, "get", code))


@mcp.tool(annotations=_ann("Wait for a recording"))
async def wait_for_recording(code: str, ctx: Context, timeout_seconds: int = 600) -> Recording:
    """Wait until the recording is done, failed or cancelled, or the timeout (max 1800 s) passes,
    reporting the stage as progress. An hour of audio takes a few minutes; call again if it returns
    still in progress."""
    deadline = time.time() + min(max(timeout_seconds, 1), 1800)
    last = None
    while True:
        v, n, msg = await _do(ctx, "progress", code)
        if (n, msg) != last:
            await ctx.report_progress(n, 7, msg)
            last = (n, msg)
        if v["status"] in ("done", "failed", "cancelled", "edit_failed") or time.time() >= deadline:
            return Recording.model_validate(v)
        await asyncio.sleep(5)


@mcp.tool(annotations=_ann("Read the transcript"))
async def get_transcript(code: str, ctx: Context, format: Literal["md", "txt", "srt", "json"] = "md",
                         offset: int = 0, limit: int | None = None) -> TranscriptPage:
    """The transcript of a done recording, one page of whole utterances: from `offset`, at most
    `limit` utterances (default: as many as fit in ~40k characters). Read on with
    offset=next_offset until next_offset is null; `total` is the number of utterances. md/txt/srt
    come in `text`, json in `utterances` (+ `meta`). Not ready yet (status editing, transcribing,
    ...) -> HTTP 409."""
    return TranscriptPage.model_validate(await _do(ctx, "transcript", code, format, offset, limit))


@mcp.tool(annotations=_ann("New upload address", read=False, idempotent=False))
async def create_upload(ctx: Context, file_name: str = "", terms: str | None = None) -> Upload:
    """A one-time address to send one audio or video file to (anything ffmpeg reads; at most
    max_bytes, 4 hours of audio): `curl -sS --fail-with-body -T <file> '<upload_url>'` within
    15 minutes. The answer of that PUT is the new recording, with its code; then
    wait_for_recording. file_name: the file's name, used as the title. terms: the name of one of the
    person's terms lists for this file ("" = none; default: their default list)."""
    return Upload.model_validate(await _do(ctx, "new_upload", file_name, terms))


@mcp.tool(annotations=_ann("Retry a failed recording", read=False, idempotent=False))
async def retry_recording(code: str, ctx: Context) -> Recording:
    """After status edit_failed: the server edits the text again (the recognition stays). After
    failed or cancelled: the recording is processed again. Not for shared copies."""
    return Recording.model_validate(await _do(ctx, "retry", code))


@mcp.tool(annotations=_ann("Recognise again", read=False, destructive=True, idempotent=False))
async def rerun(code: str, ctx: Context, terms: str | None = None, speakers: int | None = None,
                lang: Literal["uk", "ru", "en"] | None = None, langs: str | None = None) -> Recording:
    """Recognise a processed recording again with another terms list (terms: a list name, "" =
    none) and/or options: speakers (exact number), lang (one language for the whole file), langs
    (allowed set, e.g. "uk,en"). The text is replaced (and corrected by the server again); it
    counts against the monthly hours. Not for shared copies."""
    return Recording.model_validate(await _do(ctx, "rerun", code, terms, speakers, lang, langs))


@mcp.tool(annotations=_ann("Cancel processing", read=False, destructive=True))
async def cancel_recording(code: str, ctx: Context) -> Recording:
    """Stop the processing of a queued or running recording (it can be retried later)."""
    return Recording.model_validate(await _do(ctx, "cancel", code))


@mcp.tool(annotations=_ann("Delete a recording", read=False, destructive=True))
async def delete_recording(code: str, ctx: Context) -> Done:
    """Delete the recording now, with its audio and transcript. It cannot be undone: ask the person
    first."""
    return Done.model_validate(await _do(ctx, "delete", code))


# ------------------------------------------------------------------ terms lists
@mcp.tool(annotations=_ann("Terms lists"))
async def list_terms(ctx: Context) -> TermsLists:
    """The person's terms lists (names, products, jargon spelled right): name, number of terms,
    which one new recordings use by default."""
    return TermsLists(lists=[TermsList.model_validate(x) for x in await _do(ctx, "terms_lists")])


@mcp.tool(annotations=_ann("Read a terms list"))
async def get_terms(name: str, ctx: Context) -> str:
    """One terms list as text: one term per line, '#' comments, 'Term = how it is said, variant'
    when the spelling does not tell."""
    return await _do(ctx, "terms_get", name)


@mcp.tool(annotations=_ann("Write a terms list", read=False, destructive=True))
async def put_terms(name: str, text: str, ctx: Context) -> TermsList:
    """Create or replace a terms list (the whole text, at most 64 KB): one term per line, '#'
    comments, 'Term = how it is said, variant' for words recognised wrongly (e.g.
    'RabbitMQ = ребіт, реббіт'). Replacing loses the old text."""
    return TermsList.model_validate(await _do(ctx, "terms_put", name, text))


@mcp.tool(annotations=_ann("Delete a terms list", read=False, destructive=True))
async def delete_terms(name: str, ctx: Context) -> Done:
    """Delete one of the person's terms lists (recordings already made keep their text)."""
    return Done.model_validate(await _do(ctx, "terms_delete", name))


@mcp.tool(annotations=_ann("Default terms list", read=False))
async def set_default_terms(name: str, ctx: Context) -> Done:
    """The terms list new recordings (extension, bot, uploads) use; "" = none."""
    return Done.model_validate(await _do(ctx, "set_default_terms", name))


# ------------------------------------------------------------------ resource and prompt
@mcp.resource("rt://recordings/{code}/transcript.md", name="transcript", title="Transcript (markdown)",
              mime_type="text/markdown",
              description="The whole transcript of one of the person's done recordings, by its code")
async def transcript_resource(code: str, ctx: Context) -> str:
    return await _do(ctx, "whole_transcript", code)


@mcp.prompt(name="transcribe_and_read", title="Transcribe a file or read a recording")
def transcribe_and_read(file_or_code: str = "", context: str = "") -> str:
    """The order of work for one recording: upload or find it, wait, read, deliver."""
    about = f" Context from the person (names, company, topic): {context}." if context else ""
    target = file_or_code or "the person's recording"
    return (f"Work with {target} in rt-transcriptor.{about}\n"
            "1. A recording code (6 characters, e.g. K7Q2MX): get_recording(code). A file: put names, products "
            "and jargon from the context into a terms list first (put_terms), then create_upload(file_name, terms) "
            "and send the file with the curl command it gives; its answer has the new code.\n"
            "2. wait_for_recording(code) until done (call again while it is still in progress).\n"
            "3. get_transcript(code, format='md'), following next_offset until it is null.\n"
            "4. Give the person the readable transcript (or save it where they ask). Rename 'Спікер N' only in the "
            "copy you deliver, when the talk or the person makes the names clear. Summaries only if asked.")
