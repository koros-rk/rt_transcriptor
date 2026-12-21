"""MCP tools for rt-transcriptor. The same tools work

  * over streamable HTTP:  mounted by the server at http://127.0.0.1:8765/mcp/. There they call the
                           server's job operations directly (service.Jobs, bound by create_app);
  * over stdio:            `rt-mcp`, a separate process: it calls the HTTP API at RT_SERVER_URL
                           (default http://127.0.0.1:8765) with RT_API_KEY.

Errors read the same either way: "HTTP <status>: <detail>". Every tool has annotations (read-only,
destructive) and an output schema; wait_for_job reports progress."""

from __future__ import annotations

import asyncio
import functools
import re
import time
from typing import Any, Literal

import anyio
import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict

from . import __version__
from .config import settings
from .service import ADMIN, Edit, Jobs, PathJob, Rerun, ServiceError, validate
from .users import Principal

INSTRUCTIONS = """Speaker-separated transcription of calls, meetings and videos (Ukrainian, Russian,
English, code-switching, English IT terms).
Workflow: transcribe_file(path) -> wait_for_job (call again while it is still queued/running) ->
get_edit_request -> post-edit the lines following its `rules` (check its `low_confidence` words and
`unclear` fragments first, spell terms as in its `terms`) -> apply_edits with only the changed lines
-> get_transcript, page by page: follow next_offset until it is null.
Paths are files ON THE SERVER MACHINE (inside its RT_ALLOWED_DIRS; in a container, the mounted
folder, e.g. /work/...). Domain terms (names, products, jargon) go in `terms` of transcribe_file or
rerun; rerun repeats only ASR and sets earlier edits aside. mode=model (a local LLM pass, small gain)
is for recordings that must not reach any model provider: then deliver its result without your own
edit."""

mcp = MCPServer(name="rt-transcriptor", instructions=INSTRUCTIONS, version=__version__)

_jobs: Jobs | None = None  # set inside rt-server: the tools then call it, not the HTTP API

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
STAGES = ("queued", "extract", "preprocess", "diarize", "asr", "outputs", "local_edit", "done")


# ------------------------------------------------------------------ output schemas
class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")  # the server may add fields; clients must ignore them


class Job(_Open):
    id: str
    status: Literal["queued", "running", "done", "failed", "cancelled"]
    input_name: str | None = None
    options: dict[str, Any] = {}
    created: float | None = None
    started: float | None = None
    finished: float | None = None
    error: str | None = None
    stage: dict[str, Any] | None = None  # live pipeline stage: {"stage": "asr", "turns": 120, ...}
    queue_position: int | None = None  # queued jobs ahead of this one
    result: dict[str, Any] | None = None  # done: mode, files, seconds, asr_model, ...
    agent_edited: bool | None = None
    terms: int | None = None  # how many domain terms the job has (the text stays private)


class TranscriptPage(_Open):
    job_id: str
    format: Literal["md", "txt", "srt", "json"]
    raw: bool
    total: int  # utterances in the transcript
    offset: int
    count: int  # utterances in this page
    next_offset: int | None  # pass as offset for the next page; null = this was the last one
    text: str | None = None  # md / txt / srt; the first page of md starts with its title
    utterances: list[dict[str, Any]] | None = None  # json
    meta: dict[str, Any] | None = None  # json: source, speakers, lang, duration_sec, ...


class EditRequest(_Open):
    request: dict[str, Any]
    rules: str
    input_tsv: str
    low_confidence: str
    terms: str
    unclear: str


class Applied(_Open):
    applied: int
    batch: str
    utterances: int
    message: str


# ------------------------------------------------------------------ plumbing
def bind(jobs: Jobs | None) -> None:
    global _jobs
    _jobs = jobs


def _principal(ctx: Context | None) -> Principal:
    """Who calls: over HTTP (/mcp/) the Guard put the caller in the request's state: a person whose
    agent logged in (OAuth, oauth.py) or the local admin (RT_API_KEY). Without a request (an
    in-process client) the caller is this machine's admin."""
    try:
        req = ctx.request_context.request if ctx is not None else None
    except ValueError:  # no request context at all
        req = None
    if req is None:
        return ADMIN
    p = (req.scope.get("state") or {}).get("principal")
    if p is None:
        raise ToolError("HTTP 401: not logged in")
    return p


async def _local(ctx: Context | None, op: str, *args) -> Any:
    """A Jobs operation in a worker thread (sqlite, files, apply-edits block), as the caller."""
    fn = functools.partial(getattr(_jobs, op), _principal(ctx), *args)
    try:
        return await anyio.to_thread.run_sync(fn)
    except ServiceError as e:
        raise ToolError(f"HTTP {e.status}: {e.detail}") from e


def _valid(model, data, what=""):
    try:
        return validate(model, data, what)
    except ServiceError as e:
        raise ToolError(f"HTTP {e.status}: {e.detail}") from e


def _client() -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
    return httpx.AsyncClient(base_url=settings.base_url, headers=headers, timeout=120)


def _jid(job_id: str) -> str:
    # job ids are 12 hex chars; anything else could steer the request path/query (e.g. "x?purge=true")
    if not re.fullmatch(r"[0-9a-f]{12}", job_id):
        raise ToolError(f"invalid job_id {job_id!r} (expected 12 hex characters)")
    return job_id


async def _call(method: str, path: str, **kw) -> Any:
    # rt-mcp: the HTTP API. Errors are raised as ToolError: any other exception reaches the client
    # only as "Error executing tool <name>", without the status code or the server's detail.
    try:
        async with _client() as c:
            r = await c.request(method, path, **kw)
    except httpx.HTTPError as e:
        raise ToolError(f"rt-server not reachable at {settings.base_url}: {type(e).__name__}: {e}") from e
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text
        if isinstance(detail, list):  # FastAPI's validation errors: as the mounted tools word them
            detail = "; ".join(f"{'.'.join(str(x) for x in e.get('loc', [])[1:]) or 'value'}: {e.get('msg')}"
                               if isinstance(e, dict) else str(e) for e in detail)
        raise ToolError(f"HTTP {r.status_code}: {detail}")
    return r.json() if "json" in r.headers.get("content-type", "") else r.text


async def _get_job(ctx: Context | None, jid: str) -> dict:
    if _jobs:
        return await _local(ctx, "get", jid)
    return await _call("GET", f"/jobs/{jid}")


async def _page(ctx: Context | None, jid: str, format: str, raw: bool, offset: int, limit: int | None) -> dict:
    if _jobs:
        return await _local(ctx, "transcript_page", jid, format, raw, offset, limit)
    params = {"format": format, "raw": raw, "page": True, "offset": offset,
              **({"limit": limit} if limit is not None else {})}
    return await _call("GET", f"/jobs/{jid}/transcript", params=params)


def _progress(j: dict) -> tuple[float, str]:
    """(stage number of len(STAGES) - 1, message) for a job."""
    st = (j.get("stage") or {}).get("stage")
    if j["status"] == "queued":
        return 0, f"queued, {j.get('queue_position') or 0} job(s) ahead"
    if j["status"] != "running":
        return len(STAGES) - 1, j["status"]
    n = STAGES.index(st) if st in STAGES else 1
    extra = (j.get("stage") or {}).get("turns")
    return n, f"{st or 'starting'}" + (f" ({extra} speaker turns)" if extra else "")


# ------------------------------------------------------------------ tools
@mcp.tool(annotations=ToolAnnotations(title="Server and pipeline info", readOnlyHint=True, openWorldHint=False))
async def platform_info(ctx: Context) -> dict[str, Any]:
    """Server health and pipeline capabilities (platform, ASR backends, local LLMs, queue)."""
    if _jobs:
        if not _principal(ctx).admin:  # a person's agent: like the public /health
            return {"status": "ok", "version": __version__}
        return await anyio.to_thread.run_sync(_jobs.health)
    return await _call("GET", "/health")


class Me(_Open):
    user: str
    role: Literal["user", "admin"]
    jobs_tools: bool  # transcribe_file, job_status, ...: the server's admin only


@mcp.tool(annotations=ToolAnnotations(title="Who am I", readOnlyHint=True, openWorldHint=False))
async def whoami(ctx: Context) -> Me:
    """The account this agent works for: the person who logged in (MCP login with the account from
    the Telegram bot) or the server's admin (API key, local). The job tools are the admin's."""
    if _jobs is None:  # rt-mcp: the server's admin by its API key
        return Me(user="admin", role="admin", jobs_tools=True)
    p = _principal(ctx)
    return Me(user=p.user, role=p.role, jobs_tools=p.admin)


@mcp.tool(annotations=ToolAnnotations(title="Transcribe a file", readOnlyHint=False, destructiveHint=False,
                                      idempotentHint=False, openWorldHint=False))
async def transcribe_file(path: str, mode: Literal["headless", "model"] = "headless", speakers: int | None = None,
                          lang: Literal["uk", "ru", "en"] | None = None, prompt: str | None = None,
                          llm: str | None = None, no_diarize: bool = False, terms: str | None = None,
                          terms_path: str | None = None, ctx: Context | None = None) -> Job:
    """Queue a transcription of an audio/video file by its absolute path ON THE SERVER MACHINE.

    path: must exist where rt-server runs and lie inside its RT_ALLOWED_DIRS. If the server runs
          in a container (Docker) or elsewhere, pass the path as the server sees it (e.g.
          /work/call.m4a for a file in the mounted work folder), or your own path if the server's
          RT_PATH_MAP maps your folder (client_prefix=server_prefix). There is no upload tool:
          files outside the shared folders go through HTTP multipart POST /jobs.

    mode: headless (default) = raw ASR transcript + edit request for you to post-edit;
          model = also post-edited by a local LLM (llm, default qwen3.5-9b); for recordings that
          must stay off any model provider.
    speakers: exact number of speakers if known (improves separation).
    lang: force one language for the whole file; default = detected per speaker turn.
    prompt: names/terms hint for Russian Whisper turns (servers that hear Russian with GigaAM ignore it;
            prefer terms).
    terms: domain terms for every model, the text of a terms file: one term per line, '#' comments,
           'Term = how it is said, variant' when the spelling does not tell. Names written as they
           sound are replaced; the list reaches the final edit (get_edit_request -> terms).
    terms_path: the same as a file on the server machine (path rules as for `path`), instead of terms.
    Returns the job (id, status). Then call wait_for_job.
    """
    opts = {k: v for k, v in {"mode": mode, "speakers": speakers, "lang": lang, "prompt": prompt,
                              "llm": llm, "no_diarize": no_diarize, "terms": terms}.items()
            if v is not None and v is not False}
    body = {"path": path, "options": opts, **({"terms_path": terms_path} if terms_path else {})}
    if _jobs:
        return Job.model_validate(await _local(ctx, "create_from_path", _valid(PathJob, body)))
    return Job.model_validate(await _call("POST", "/jobs/from-path", json=body))


@mcp.tool(annotations=ToolAnnotations(title="Job status", **READ.model_dump(exclude_none=True)))
async def job_status(job_id: str, ctx: Context) -> Job:
    """Job status: queued/running/done/failed/cancelled, current pipeline stage, result files."""
    return Job.model_validate(await _get_job(ctx, _jid(job_id)))


@mcp.tool(annotations=ToolAnnotations(title="Wait for a job", **READ.model_dump(exclude_none=True)))
async def wait_for_job(job_id: str, ctx: Context, timeout_seconds: int = 600) -> Job:
    """Block until the job is done/failed/cancelled or the timeout (max 1800 s) passes, reporting
    the pipeline stage as progress. A 15-min call takes ~1.5-2 min on an M5; call again if it
    returns still queued/running."""
    jid = _jid(job_id)
    deadline = time.time() + min(max(timeout_seconds, 1), 1800)
    last = None
    while True:
        j = await _get_job(ctx, jid)
        n, msg = _progress(j)
        if (n, msg) != last:
            await ctx.report_progress(n, len(STAGES) - 1, msg)
            last = (n, msg)
        if j["status"] in ("done", "failed", "cancelled") or time.time() >= deadline:
            return Job.model_validate(j)
        await asyncio.sleep(3)


@mcp.tool(annotations=ToolAnnotations(title="Recent jobs", **READ.model_dump(exclude_none=True)))
async def list_jobs(ctx: Context, limit: int = 20) -> list[Job]:
    """Recent jobs, newest first (limit 1-500)."""
    limit = min(max(limit, 1), 500)
    rows = await _local(ctx, "list", limit) if _jobs else await _call("GET", "/jobs", params={"limit": limit})
    return [Job.model_validate(j) for j in rows]


@mcp.tool(annotations=ToolAnnotations(title="Read the transcript", **READ.model_dump(exclude_none=True)))
async def get_transcript(job_id: str, format: Literal["md", "txt", "srt", "json"] = "md", raw: bool = False,
                         offset: int = 0, limit: int | None = None, ctx: Context | None = None) -> TranscriptPage:
    """The transcript of a finished job (current version, after any applied edits), one page of
    whole utterances: from `offset`, at most `limit` utterances (default: as many as fit in ~40k
    characters). Read on with offset=next_offset until next_offset is null; `total` is the number
    of utterances. md/txt/srt come in `text`, json in `utterances` (+ `meta`).
    raw=True returns the untouched ASR output (json)."""
    return TranscriptPage.model_validate(await _page(ctx, _jid(job_id), format, raw, offset, limit))


@mcp.tool(annotations=ToolAnnotations(title="Edit request", **READ.model_dump(exclude_none=True)))
async def get_edit_request(job_id: str, ctx: Context) -> EditRequest:
    """What a final agent needs for the readable post-edit: `rules` (follow them exactly),
    `input_tsv` (index<TAB>speaker<TAB>lang<TAB>text, index = raw utterance index),
    `low_confidence` (index<TAB>word(p) ... — words the recogniser was unsure about; check them
    first, change one only if the context shows an error), `terms` (the job's domain terms, right
    spelling: the rules' edit_terms.txt), `unclear` (index<TAB>fragment the recogniser could not make
    out: the rules' edit_unclear.tsv) and the output format. Then call
    apply_edits with only the changed lines."""
    jid = _jid(job_id)
    if _jobs:
        return EditRequest.model_validate(await _local(ctx, "edit_request", jid))
    return EditRequest.model_validate(await _call("GET", f"/jobs/{jid}/edit-request"))


@mcp.tool(annotations=ToolAnnotations(title="Apply post-edits", readOnlyHint=False, destructiveHint=False,
                                      idempotentHint=True, openWorldHint=False))
async def apply_edits(job_id: str, edits: list[dict], ctx: Context) -> Applied:
    """Apply post-edits: [{"i": raw_index, "text": "new text or empty to remove", "lang": "uk|ru|en" (optional)}];
    an entry without "text" only changes the line's language label.
    Can be called several times (e.g. one call per ~60-line chunk); indices always refer to the raw
    transcript, and sending an index again replaces that line (the raw ASR stays: get_transcript raw=True).
    A call is all-or-nothing: one bad entry and nothing is applied."""
    jid = _jid(job_id)
    if _jobs:
        v = await _local(ctx, "apply_edits", jid, [_valid(Edit, e, f"edits[{n}].") for n, e in enumerate(edits)])
    else:
        v = await _call("POST", f"/jobs/{jid}/edits", json=edits)
    return Applied.model_validate(v)


async def _rerun(ctx: Context | None, job_id: str, prompt: str | None, terms: str | None, terms_path: str | None,
                 options: dict | None) -> Job:
    body = {k: v for k, v in {"prompt": prompt, "terms": terms, "terms_path": terms_path,
                              "options": options}.items() if v is not None}
    if not body:
        raise ToolError("give prompt, terms, terms_path or options")
    jid = _jid(job_id)
    if _jobs:
        return Job.model_validate(await _local(ctx, "rerun", jid, _valid(Rerun, body)))
    return Job.model_validate(await _call("POST", f"/jobs/{jid}/rerun", json=body))


RERUN = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


@mcp.tool(annotations=ToolAnnotations(title="Re-run ASR", **RERUN.model_dump(exclude_none=True)))
async def rerun(job_id: str, terms: str | None = None, terms_path: str | None = None, prompt: str | None = None,
                options: dict | None = None, ctx: Context | None = None) -> Job:
    """Re-run ASR of a finished job's file with new domain terms and/or options. Diarization is cached,
    so only ASR repeats. Earlier agent edits are set aside (kept on disk, not applied): post-edit again
    after.
    terms: text of a terms file (as in transcribe_file), "" = none; terms_path: such a file on the
           server machine. Without new terms the job keeps the ones it ran with.
    prompt: names/terms hint, used only by Russian Whisper turns (prefer terms).
    options: transcription options to change, e.g. {"speakers": 3} or {"lang": "uk"} (the fields of
             HTTP POST /jobs options); the others stay as they were."""
    return await _rerun(ctx, job_id, prompt, terms, terms_path, options)


@mcp.tool(annotations=ToolAnnotations(title="Re-run ASR (old name)", **RERUN.model_dump(exclude_none=True)))
async def rerun_with_hint(job_id: str, prompt: str | None = None, terms: str | None = None,
                          terms_path: str | None = None, ctx: Context | None = None) -> Job:
    """Deprecated name of `rerun` (kept for older agents and skills): the same without `options`."""
    return await _rerun(ctx, job_id, prompt, terms, terms_path, None)


@mcp.tool(annotations=ToolAnnotations(title="Cancel a job", readOnlyHint=False, destructiveHint=True,
                                      idempotentHint=True, openWorldHint=False))
async def cancel_job(job_id: str, ctx: Context) -> Job:
    """Cancel a queued or running job (a finished job is returned unchanged; nothing is deleted)."""
    jid = _jid(job_id)
    if _jobs:
        return Job.model_validate(await _local(ctx, "cancel", jid))
    return Job.model_validate(await _call("DELETE", f"/jobs/{jid}"))


# ------------------------------------------------------------------ resource and prompt
@mcp.resource("rt://jobs/{job_id}/transcript.md", name="transcript", title="Transcript (markdown)",
              mime_type="text/markdown",
              description="The whole current transcript of a finished job, for a client to attach as context")
async def transcript_resource(job_id: str, ctx: Context) -> str:
    jid = _jid(job_id)
    if _jobs:
        return await _local(ctx, "transcript", jid, "md", False)
    return await _call("GET", f"/jobs/{jid}/transcript", params={"format": "md"})


@mcp.prompt(name="transcribe_and_read", title="Transcribe a recording and deliver a readable transcript")
def transcribe_and_read(path: str, speakers: str = "", context: str = "") -> str:
    """The workflow for one recording: transcribe, post-edit, deliver."""
    who = f" There are {speakers} speakers." if speakers else ""
    about = f" Context from the user (names, company, topic): {context}." if context else ""
    return (f"Transcribe {path} with rt-transcriptor.{who}{about}\n"
            "1. transcribe_file(path" + (f", speakers={speakers}" if speakers else "") +
            "; put names, products and jargon from the context in `terms`, one per line), then "
            "wait_for_job until it is done (call it again while it is queued or running).\n"
            "2. get_edit_request: read the whole conversation first; follow `rules` exactly; check the "
            "`low_confidence` words and `unclear` fragments; spell terms as in `terms`.\n"
            "3. apply_edits with only the changed lines, each with its full new text, about 60 lines per call.\n"
            "4. get_transcript(format='md'), following next_offset until it is null, and give the user the "
            "whole readable transcript (or save it where they ask). Rename 'Спікер N' only in the copy you "
            "deliver, and only when the talk or the user makes the names clear.")


def main_stdio() -> None:
    bind(None)  # a process of its own: the server is reached over HTTP
    mcp.run("stdio")
