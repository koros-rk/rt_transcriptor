"""MCP tools for rt-transcriptor. The same tools work

  * over streamable HTTP:  mounted by the server at http://127.0.0.1:8765/mcp/. There they call the
                           server's job operations directly (service.Jobs, bound by create_app);
  * over stdio:            `rt-mcp`, a separate process: it calls the HTTP API at RT_SERVER_URL
                           (default http://127.0.0.1:8765) with RT_API_KEY.

Errors read the same either way: "HTTP <status>: <detail>"."""

from __future__ import annotations

import asyncio
import functools
import re
import time
from typing import Any, Literal

import anyio
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .config import settings
from .service import ADMIN, Edit, Jobs, PathJob, Rerun, ServiceError, validate
from .users import Principal

INSTRUCTIONS = """Local speaker-separated transcription of calls/videos (Ukrainian, Russian, English).
Workflow: transcribe_file -> wait_for_job -> (headless mode) get_edit_request, post-edit the
lines following its rules, apply_edits -> get_transcript. Files are referenced by absolute
path on the server machine; when the server runs in a container, use a path in a folder mounted
into it (e.g. /work/...) or a client path covered by the server's RT_PATH_MAP. The final readable post-edit is the agent's job in headless mode;
mode=model adds a local-LLM pass (small gain) before it."""

mcp = MCPServer(name="rt-transcriptor", instructions=INSTRUCTIONS, version=__version__)

_jobs: Jobs | None = None  # set inside rt-server: the tools then call it, not the HTTP API


def bind(jobs: Jobs | None) -> None:
    global _jobs
    _jobs = jobs


def _principal() -> Principal:
    # the mounted /mcp/ sits behind the Guard's API key, so its caller is the local admin
    # (docs/design/mcp.md: M3 replaces this with the person who logged in)
    return ADMIN


async def _local(op: str, *args) -> Any:
    """A Jobs operation in a worker thread (sqlite, files, apply-edits block)."""
    fn = functools.partial(getattr(_jobs, op), _principal(), *args)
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
    # async: when mounted inside the server these tools call the same event loop's API.
    # Errors are raised as ToolError: any other exception reaches the client only as
    # "Error executing tool <name>", without the status code or the server's detail.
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
        raise ToolError(f"HTTP {r.status_code}: {detail}")
    return r.json() if "json" in r.headers.get("content-type", "") else r.text


async def _get_job(jid: str) -> dict:
    if _jobs:
        return await _local("get", jid)
    return await _call("GET", f"/jobs/{jid}")


@mcp.tool()
async def platform_info() -> dict:
    """Server health and pipeline capabilities (platform, ASR backends, local LLMs, queue)."""
    if _jobs:
        return await anyio.to_thread.run_sync(_jobs.health)
    return await _call("GET", "/health")


@mcp.tool()
async def transcribe_file(path: str, mode: Literal["headless", "model"] = "headless", speakers: int | None = None,
                    lang: Literal["uk", "ru", "en"] | None = None, prompt: str | None = None,
                    llm: str | None = None, no_diarize: bool = False, terms: str | None = None,
                    terms_path: str | None = None) -> dict:
    """Queue a transcription of an audio/video file by its absolute path ON THE SERVER MACHINE.

    path: must exist where rt-server runs and lie inside its RT_ALLOWED_DIRS. If the server runs
          in a container (Docker) or elsewhere, pass the path as the server sees it (e.g.
          /work/call.m4a for a file in the mounted work folder), or your own path if the server's
          RT_PATH_MAP maps your folder (client_prefix=server_prefix). There is no upload tool:
          files outside the shared folders go through HTTP multipart POST /jobs.

    mode: headless (default) = raw ASR transcript + edit request for you to post-edit;
          model = also post-edited by a local LLM (llm, default qwen3.5-9b).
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
        return await _local("create_from_path", _valid(PathJob, body))
    return await _call("POST", "/jobs/from-path", json=body)


@mcp.tool()
async def job_status(job_id: str) -> dict:
    """Job status: queued/running/done/failed/cancelled, current pipeline stage, result files."""
    return await _get_job(_jid(job_id))


@mcp.tool()
async def wait_for_job(job_id: str, timeout_seconds: int = 600) -> dict:
    """Block until the job is done/failed/cancelled or the timeout (max 1800 s) passes.
    A 15-min call takes ~1.5-2 min on an M5; call again if it returns still running."""
    deadline = time.time() + min(max(timeout_seconds, 1), 1800)
    while True:
        j = await _get_job(_jid(job_id))
        if j["status"] in ("done", "failed", "cancelled") or time.time() >= deadline:
            return j
        await asyncio.sleep(3)


@mcp.tool()
async def list_jobs(limit: int = 20) -> list:
    """Recent jobs, newest first (limit 1-500)."""
    limit = min(max(limit, 1), 500)
    if _jobs:
        return await _local("list", limit)
    return await _call("GET", "/jobs", params={"limit": limit})


@mcp.tool()
async def get_transcript(job_id: str, format: Literal["md", "txt", "srt", "json"] = "md", raw: bool = False) -> Any:
    """The transcript of a finished job (current version, after any applied edits).
    raw=True returns the untouched ASR output (json)."""
    jid = _jid(job_id)
    if _jobs:
        return await _local("transcript", jid, format, raw)
    return await _call("GET", f"/jobs/{jid}/transcript", params={"format": format, "raw": raw})


@mcp.tool()
async def get_edit_request(job_id: str) -> dict:
    """What a final agent needs for the readable post-edit: `rules` (follow them exactly),
    `input_tsv` (index<TAB>speaker<TAB>lang<TAB>text, index = raw utterance index),
    `low_confidence` (index<TAB>word(p) ... — words the recogniser was unsure about; check them
    first, change one only if the context shows an error), `terms` (the job's domain terms, right
    spelling: the rules' edit_terms.txt), `unclear` (index<TAB>fragment the recogniser could not make
    out: the rules' edit_unclear.tsv) and the output format. Then call
    apply_edits with only the changed lines."""
    jid = _jid(job_id)
    if _jobs:
        return await _local("edit_request", jid)
    return await _call("GET", f"/jobs/{jid}/edit-request")


@mcp.tool()
async def apply_edits(job_id: str, edits: list[dict]) -> dict:
    """Apply post-edits: [{"i": raw_index, "text": "new text or empty to remove", "lang": "uk|ru|en" (optional)}];
    an entry without "text" only changes the line's language label.
    Can be called several times (e.g. one call per ~60-line chunk); indices always refer to the raw transcript."""
    jid = _jid(job_id)
    if _jobs:
        return await _local("apply_edits", jid, [_valid(Edit, e, f"edits[{n}].") for n, e in enumerate(edits)])
    return await _call("POST", f"/jobs/{jid}/edits", json=edits)


@mcp.tool()
async def rerun_with_hint(job_id: str, prompt: str | None = None, terms: str | None = None,
                          terms_path: str | None = None) -> dict:
    """Re-run ASR of the same file with a names/terms hint (prompt: only Russian Whisper turns use it)
    and/or new domain terms (terms: text of a terms file, "" = none; terms_path: such a file on the
    server machine). Without new terms the job keeps the ones it ran with. Diarization is cached, so
    only ASR repeats. Earlier agent edits are set aside; post-edit again after."""
    body = {k: v for k, v in {"prompt": prompt, "terms": terms, "terms_path": terms_path}.items() if v is not None}
    if not body:
        raise ToolError("give prompt, terms or terms_path")
    jid = _jid(job_id)
    if _jobs:
        return await _local("rerun", jid, _valid(Rerun, body))
    return await _call("POST", f"/jobs/{jid}/rerun", json=body)


@mcp.tool()
async def cancel_job(job_id: str) -> dict:
    """Cancel a queued or running job (a finished job is returned unchanged; nothing is deleted)."""
    jid = _jid(job_id)
    if _jobs:
        return await _local("cancel", jid)
    return await _call("DELETE", f"/jobs/{jid}")


def main_stdio() -> None:
    bind(None)  # a process of its own: the server is reached over HTTP
    mcp.run("stdio")
