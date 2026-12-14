"""Public API for the browser recorder, a Telegram bot or a web front (design:
docs/design/recorder-extension.md, section 5). Only these routes are meant to be reachable
from the internet (through the reverse proxy); everything else stays admin/loopback-only.

  POST   /auth/login                      {"user", "password"} -> access + refresh token
  POST   /auth/refresh                    {"refresh_token"} -> new pair (the old one is spent)
  POST   /auth/logout?all=false           revoke this session (or all of the user's)
  GET    /me  ·  PATCH /me                user, settings (mode, langs), limits
  POST   /recordings                      {"platform", "meeting_id"?, "client"?, "options"?} -> {"id"}
  PUT    /recordings/{id}/chunks/{seq}    raw WebM bytes (<= 2 MB), repeated seq replaces
  POST   /recordings/{id}/finish          {"chunks": N}
  GET    /recordings  ·  GET /recordings/{id}
  GET    /recordings/{id}/transcript?format=md|txt|srt|json
  GET    /recordings/{id}/audio
  POST   /recordings/{id}/retry           edit the text again after `edit_failed`
  DELETE /recordings/{id}                 stop and delete now (audio, transcript, job)
"""

from __future__ import annotations

import json
import shutil
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from .config import settings
from .housekeeping import purge_recording
from .jobs import JobStore, Worker, edit_lock
from .recordings import MAX_CHUNK, MAX_DURATION, MAX_OPEN, RecError, RecordingStore
from .users import MAX_PASSWORD, AuthError, Principal, UserStore, norm_email


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD)


class Refresh(BaseModel):
    refresh_token: str = Field(min_length=10, max_length=200)


class RecOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["headless", "model"] | None = None
    langs: str | None = Field(None, pattern=r"^(uk|ru|en)(,(uk|ru|en))*$")
    lang: Literal["uk", "ru", "en"] | None = None
    speakers: int | None = Field(None, ge=1, le=20)


class NewRecording(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: Literal["meet", "zoom", "other"]
    meeting_id: str | None = Field(None, max_length=64, pattern=r"^[A-Za-z0-9._-]*$")
    client: dict = Field(default_factory=dict)
    options: RecOptions = RecOptions()


class AudioSources(BaseModel):
    """How many audio tracks the extension recorded, by kind."""
    remote: int = Field(0, ge=0)
    mic: int = Field(0, ge=0)
    webaudio: int = Field(0, ge=0)


class Finish(BaseModel):
    chunks: int = Field(ge=1, le=4000)
    audio: AudioSources | None = None
    reason: Literal["user", "call_end", "limit", "tab_closed"] | None = None


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["headless", "model"] | None = None
    langs: str | None = Field(None, pattern=r"^(uk|ru|en)(,(uk|ru|en))*$")


def principal(request: Request) -> Principal:
    p = request.scope.get("state", {}).get("principal")
    if p is None:
        raise HTTPException(401, "log in first", headers={"WWW-Authenticate": "Bearer"})
    return p


def client_ip(request: Request) -> str:
    """The proxy's X-Forwarded-For is trusted only when the request comes from loopback, and of it
    only the last address: that one was added by our proxy, the ones before it by the client."""
    peer = request.client.host if request.client else ""
    if settings.client_ip_header and (ip := request.headers.get(settings.client_ip_header)):
        return ip.strip()[:64]
    xff = request.headers.get("x-forwarded-for")
    if xff and peer in ("127.0.0.1", "::1"):
        return xff.split(",")[-1].strip()[:64]
    return peer


def mount(app: FastAPI, users: UserStore, recs: RecordingStore, jobs: JobStore, worker: Worker, wake,
          notifier=None) -> None:
    def err(e: Exception):
        raise HTTPException(e.status, e.detail)

    def job_error(rec: dict, job: dict | None, p: Principal) -> str | None:
        """The stored error is the end of the pipeline log (server paths, tracebacks): admins only."""
        if job and job["status"] == "done" and rec["edit_status"] == "failed":
            return f"editing failed: {rec['edit_error']}" if p.admin else "editing failed"
        if not job or job["status"] != "failed":
            return None
        return job["error"] if p.admin else "transcription failed"

    def view(rec: dict, p: Principal) -> dict:
        job = jobs.get(rec["job_id"]) if rec["job_id"] else None
        status = recs.state(rec, job)
        ended = recs.ended(rec, job)
        return {"id": rec["id"], "platform": rec["platform"], "meeting_id": rec["meeting_id"], "status": status,
                "created": rec["created"], "chunks": rec["chunks"], "bytes": rec["bytes"],
                "duration": rec["duration"], "warnings": rec["warnings"],
                "error": rec["error"] or job_error(rec, job, p), "end_reason": rec["end_reason"],
                "job_id": rec["job_id"], "user": rec["user"], "title": rec["title"], "origin": rec["origin"],
                "expires_at": ended + settings.retention_days * 86400 if ended and settings.retention_days > 0 else None}

    def reopen(rid: str) -> bool:
        """Late packets of a recording the server closed by itself: take them, drop the job made
        from the incomplete audio."""
        old = recs.reopen(rid)
        if old is False:
            return False
        if old and jobs.get(old):
            worker.cancel(old)
            if worker.wait_released(old):  # else the retention removes the cancelled job later
                with edit_lock(old):
                    shutil.rmtree(settings.jobs_dir / old, ignore_errors=True)
                    jobs.delete(old)
        return True

    def own(rid: str, p: Principal) -> dict:
        try:
            return recs.owned(rid, p.user, p.admin)
        except RecError as e:
            err(e)

    @app.post("/auth/login")
    def login(body: Login, request: Request):
        try:
            return users.login(norm_email(body.user) or body.user, body.password, client_ip(request))
        except AuthError as e:
            print(f"rt-server: login refused ({e.status}) from {client_ip(request)}", flush=True)
            err(e)

    @app.post("/auth/refresh")
    def refresh(body: Refresh):
        try:
            return users.refresh(body.refresh_token)
        except AuthError as e:
            err(e)

    @app.post("/auth/logout")
    def logout(request: Request, all: bool = False):
        principal(request)
        token = request.headers.get("authorization", "").partition(" ")[2].strip()
        users.logout(token, everywhere=all)
        return {"ok": True}

    @app.get("/me")
    def me(request: Request):
        p = principal(request)
        return {"user": p.user, "role": p.role, "settings": users.get_settings(p.user),
                "limits": {"open_recordings": MAX_OPEN, "chunk_bytes": MAX_CHUNK,
                           "recording_seconds": MAX_DURATION, "retention_days": settings.retention_days}}

    @app.patch("/me")
    def patch_me(body: Settings, request: Request):
        p = principal(request)
        if body.mode == "model" and settings.remote:
            raise HTTPException(422, "mode 'model' is not available on this server")
        return {"user": p.user, "settings": users.update_settings(p.user, body.model_dump(exclude_none=True))}

    @app.post("/recordings", status_code=201)
    def new_recording(body: NewRecording, request: Request):
        p = principal(request)
        if body.options.mode == "model" and settings.remote:
            raise HTTPException(422, "mode 'model' is not available on this server")
        if settings.quota_hours and not p.admin and recs.used_seconds(p.user) >= settings.quota_hours * 3600 \
                and users.telegram_of(p.user) not in settings.bot_admins:
            raise HTTPException(429, f"the limit of {settings.quota_hours:g} hours a month is used up")
        try:
            rec = recs.create(p.user, body.platform, body.meeting_id, body.client,
                              body.options.model_dump(exclude_none=True))
        except RecError as e:
            err(e)
        if notifier is not None:
            from .notify import recording_payload
            notifier.emit("recording_started", **recording_payload(rec))
        recs.emit("recording_started", p.user, recording_id=rec["id"])
        return view(rec, p)

    @app.put("/recordings/{rid}/chunks/{seq}", status_code=204)
    async def put_chunk(rid: str, seq: int, request: Request):
        # SQLite and file access go to a worker thread: here they would block the event loop
        rec = await run_in_threadpool(own, rid, principal(request))
        n = request.headers.get("content-length", "")
        if n.isdigit() and int(n) > MAX_CHUNK:
            raise HTTPException(413, "chunk too large")
        data = bytearray()
        async for part in request.stream():
            data += part
            if len(data) > MAX_CHUNK:
                raise HTTPException(413, "chunk too large")
        try:
            if rec["status"] in ("queued", "failed"):
                await run_in_threadpool(reopen, rid)
            await run_in_threadpool(recs.put_chunk, rec, seq, bytes(data))
        except RecError as e:
            err(e)

    @app.post("/recordings/{rid}/finish", status_code=202)
    def finish(rid: str, body: Finish, request: Request):
        p = principal(request)
        if own(rid, p)["status"] in ("queued", "failed"):
            reopen(rid)  # the last late packet may have come while the server was assembling
        # only the user's own microphone was recorded: alone in the meeting, or the extension
        # did not catch the others
        warnings = ["no_remote_audio"] if body.audio and not body.audio.remote + body.audio.webaudio else []
        if not recs.transition(rid, "receiving", "assembling", chunks_expected=body.chunks,
                               finish_at=time.time(), end_reason=body.reason, warnings=warnings):
            raise HTTPException(409, f"recording is {own(rid, p)['status']}")
        wake.set()
        return view(own(rid, p), p)

    @app.get("/recordings")
    def list_recordings(request: Request, limit: int = Query(50, ge=1, le=500), all: bool = False):
        p = principal(request)
        return [view(r, p) for r in recs.list(None if (p.admin and all) else p.user, limit)]

    @app.get("/recordings/{rid}")
    def get_recording(rid: str, request: Request):
        p = principal(request)
        return view(own(rid, p), p)

    @app.get("/recordings/{rid}/transcript")
    def rec_transcript(rid: str, request: Request, format: Literal["json", "md", "txt", "srt"] = "md"):
        who = principal(request)
        rec = own(rid, who)
        job = jobs.get(rec["job_id"]) if rec["job_id"] else None
        if not job or recs.state(rec, job) != "done":
            raise HTTPException(409, f"transcript not ready ({view(rec, who)['status']})")
        p = jobs_out(job) / f"transcript.{format}"
        if not p.exists():
            raise HTTPException(404, "transcript file missing")
        if format == "json":
            data = json.loads(p.read_text(encoding="utf-8"))
            data.pop("source", None)  # a server path
            return data
        return PlainTextResponse(p.read_text(encoding="utf-8"))

    @app.post("/recordings/{rid}/retry")
    def retry_edit(rid: str, request: Request):
        p = principal(request)
        rec = own(rid, p)
        job = jobs.get(rec["job_id"]) if rec["job_id"] else None
        if recs.state(rec, job) != "edit_failed":
            raise HTTPException(409, "only a failed edit can be repeated")
        recs.edit_retry(rec)
        wake.set()
        return view(own(rid, p), p)

    @app.get("/recordings/{rid}/audio")
    def rec_audio(rid: str, request: Request):
        who = principal(request)
        rec = own(rid, who)
        f = recs.dir(rid) / "recording.webm"
        if rec["origin"] == "upload" and (mka := recs.dir(rid) / "recording.mka").exists():
            return FileResponse(mka, media_type="audio/x-matroska", filename=f"upload-{rid[:8]}.mka")
        if not f.exists():
            raise HTTPException(409, f"audio not assembled yet ({view(rec, who)['status']})")
        return FileResponse(f, media_type="audio/webm", filename=f"{rec['platform']}-{rid[:8]}.webm")

    @app.delete("/recordings/{rid}")
    def delete_recording(rid: str, request: Request):
        own(rid, principal(request))
        # from here it is invisible; what cannot be removed yet is left to the housekeeper
        rec = recs.mark_deleting(rid)
        if rec is not None and not purge_recording(rec, recs, jobs, worker):
            wake.set()
        return {"id": rid, "deleted": True}


def jobs_out(job: dict):
    from pathlib import Path
    return Path(job["out_dir"])
