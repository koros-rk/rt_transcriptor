"""/bot/*: what the Telegram bot (bot/) may do. Design: docs/design/telegram-bot.md.

The Guard lets only requests with RT_BOT_KEY in, and never one that came through the public proxy.
`X-RT-Telegram: <id>` names the person the bot acts for; every right is checked here, not in the bot.
Refusals carry a short code in `detail` (no_account, quota, ...): the bot has the words for it.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
from pathlib import Path
from typing import Literal
from urllib.parse import unquote

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from .config import settings
from .housekeeping import deliver_shares, purge_recording
from .jobs import JobStore, Worker, drop_remote_call
from .recordings import RecError, RecordingStore, extract_audio
from .public_api import mount_terms, terms_choice
from .users import AuthError, UserStore, norm_email

MAX_FILE = 21 * 1024 * 1024   # Telegram gives bots files of up to 20 MB
MAX_UPLOAD_S = 4 * 3600
MAX_QUEUED = 3                # unfinished uploads per person
PAGE = 6
WAIT_S = 25                   # long poll of /bot/events


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Signup(In):
    email: str = Field(max_length=200)
    name: str = Field("", max_length=200)


class Title(In):
    title: str = Field(min_length=1, max_length=80)


class Share(In):
    email: str = Field(max_length=200)


class Message(In):
    message_id: int | None = None


class Prefs(In):
    notify_expiry: bool | None = None
    terms: str | None = Field(None, max_length=60, description='default terms list; "" = none')


class Decision(In):
    approve: bool


class UserSwitch(In):
    name: str
    disabled: bool


class Event(In):
    """An event the bot sends to itself later (e.g. delete the message with the password)."""
    event: Literal["delete_message"]
    after: float = Field(ge=0, le=47 * 3600)
    data: dict


def mount(app: FastAPI, users: UserStore, recs: RecordingStore, jobs: JobStore, worker: Worker, wake) -> None:
    def is_admin(tg: int) -> bool:
        return tg in settings.bot_admins

    def telegram(request: Request) -> int:
        v = request.headers.get("x-rt-telegram", "")
        if not v.isdigit():
            raise HTTPException(400, "X-RT-Telegram is missing")
        return int(v)

    def person(tg: int = Depends(telegram)) -> dict:
        u = users.by_telegram(tg)
        if u is None:
            raise HTTPException(403, "no_account")
        if u["disabled"]:
            raise HTTPException(403, "disabled")
        return {**u, "tg": tg, "admin": is_admin(tg)}

    def admin(tg: int = Depends(telegram)) -> int:
        if not is_admin(tg):
            raise HTTPException(404, "not found")
        return tg

    def own(rid: str, u: dict) -> dict:
        try:
            return recs.owned(rid, u["name"])  # a bot admin has no look into other people's recordings
        except RecError as e:
            raise HTTPException(e.status, "not_found")

    def job_of(rec: dict) -> dict | None:
        return jobs.get(rec["job_id"]) if rec["job_id"] else None

    def view(rec: dict, detail: bool = False) -> dict:
        job = job_of(rec)
        status = recs.state(rec, job)
        v = {k: rec[k] for k in ("id", "code", "title", "platform", "origin", "shared_by", "created", "duration",
                                 "warnings")}
        v.update(status=status, message_id=rec["bot_msg"], retry=bool(job) and status in ("failed", "cancelled", "edit_failed"))
        if status == "receiving":
            v["duration"] = (rec["last_chunk"] or rec["created"]) - rec["created"]
        if status == "queued" and job:
            v["queue_position"] = jobs.queue_position(job["id"])
        if status == "transcribing":
            v["stage"] = _json(Path(job["out_dir"]) / "pipeline_status.json").get("stage")
        ended = recs.ended(rec, job)
        v["expires_at"] = ended + settings.retention_days * 86400 if ended and settings.retention_days > 0 else None
        if detail and status == "done":
            t = _json(Path(job["out_dir"]) / "transcript.json")
            v["speakers"] = t.get("speakers")
            v["languages"] = sorted({x for u in t.get("utterances", []) for x in str(u.get("lang", "")).split("+") if x})
        return v

    def quota(u: dict) -> dict:
        limit = 0 if u["admin"] or u["role"] == "admin" else settings.quota_hours
        return {"used_hours": round(recs.used_seconds(u["name"]) / 3600, 2), "limit_hours": limit,
                "queued": recs.unfinished_uploads(u["name"]), "max_queued": MAX_QUEUED}

    # ---- account -------------------------------------------------------------------------
    @app.get("/bot/me")
    def bot_me(tg: int = Depends(telegram)):
        u = users.by_telegram(tg)
        if u is None:
            s = users.signup_of(tg)
            return {"state": s["state"] if s else "new", "email": s["email"] if s else None, "admin": is_admin(tg),
                    "editing": recs.editing}
        u = {**u, "admin": is_admin(tg)}
        return {"state": "disabled" if u["disabled"] else "active", "email": u["name"], "admin": u["admin"],
                "settings": users.get_settings(u["name"]), "quota": quota(u), "counts": recs.counts(u["name"]),
                "retention_days": settings.retention_days, "editing": recs.editing}

    @app.post("/bot/signup")
    def signup(body: Signup, tg: int = Depends(telegram)):
        email = norm_email(body.email)
        if email is None:
            raise HTTPException(422, "bad_email")
        try:
            new = users.request_signup(tg, email, body.name)
        except AuthError as e:
            raise HTTPException(e.status, e.detail)
        if is_admin(tg):
            users.approve(tg)
            return {"state": "active", "email": email}
        if new:
            recs.emit("access_request", to=list(settings.bot_admins), tg=tg, email=email, name=body.name)
        return {"state": "pending", "email": email}

    @app.post("/bot/password")
    def password(u: dict = Depends(person)):
        return {"login": u["name"], "password": users.new_password(u["name"])}

    @app.patch("/bot/me")
    def prefs(body: Prefs, u: dict = Depends(person)):
        changes = body.model_dump(exclude_none=True)
        if "terms" in changes:
            changes["terms"] = terms_choice(users, u["name"], changes["terms"])
        return users.update_settings(u["name"], changes)

    # ---- connected agents (MCP login, oauth.py) --------------------------------------------
    @app.get("/bot/agents")
    def agents(u: dict = Depends(person)):
        return {"agents": users.agents(u["name"]),
                "mcp_url": (settings.public_url + "/mcp/") if settings.public_url else None}

    @app.delete("/bot/agents")
    def disconnect_all(u: dict = Depends(person)):
        return {"disconnected": users.disconnect_agent(u["name"])}

    @app.delete("/bot/agents/{aid}")
    def disconnect(aid: str, u: dict = Depends(person)):
        if not users.disconnect_agent(u["name"], aid):
            raise HTTPException(404, "not_found")
        return {"disconnected": 1}

    # ---- terms lists: the same as /me/terms of the public API ----------------------------
    def person_name(u: dict = Depends(person)) -> str:
        return u["name"]

    mount_terms(app, "/bot/terms", users, person_name)

    @app.delete("/bot/me")
    def delete_me(u: dict = Depends(person)):
        users.delete(u["name"])  # first: no new packets or logins from here on
        for rec in recs.list(u["name"], 100_000):
            recs.mark_deleting(rec["id"])  # files: the housekeeper
        recs.forget_user(u["name"])
        wake.set()
        return {"deleted": True}

    # ---- recordings ----------------------------------------------------------------------
    @app.get("/bot/recordings")
    def bot_recordings(filter: Literal["all", "active", "shared"] = "all", page: int = Query(0, ge=0, le=10_000),
                       u: dict = Depends(person)):
        rows, total = recs.page(u["name"], filter, page * PAGE, PAGE)
        return {"items": [view(r) for r in rows], "total": total, "page": page, "page_size": PAGE}

    @app.get("/bot/recordings/by-code/{code}")
    def bot_recording_by_code(code: str, u: dict = Depends(person)):
        try:
            return view(recs.by_code(code, u["name"]), detail=True)
        except RecError as e:
            raise HTTPException(e.status, "not_found")

    @app.get("/bot/recordings/{rid}")
    def bot_recording(rid: str, u: dict = Depends(person)):
        return view(own(rid, u), detail=True)

    @app.patch("/bot/recordings/{rid}")
    def rename(rid: str, body: Title, u: dict = Depends(person)):
        own(rid, u)
        title = " ".join(body.title.split())
        if not title:
            raise HTTPException(422, "bad_title")
        recs.update(rid, title=title)
        return view(own(rid, u), detail=True)

    @app.delete("/bot/recordings/{rid}")
    def remove(rid: str, u: dict = Depends(person)):
        own(rid, u)
        rec = recs.mark_deleting(rid)
        if rec is not None and not purge_recording(rec, recs, jobs, worker):
            wake.set()
        return {"deleted": True}

    @app.post("/bot/recordings/{rid}/retry")
    def retry(rid: str, u: dict = Depends(person)):
        rec = own(rid, u)
        job = job_of(rec)
        if job and recs.state(rec, job) == "edit_failed":
            recs.edit_retry(rec)
            wake.set()
            return view(own(rid, u))
        if not job or job["status"] not in ("failed", "cancelled"):
            raise HTTPException(409, "cannot_retry")
        drop_remote_call(job["out_dir"])
        (Path(job["out_dir"]) / "pipeline_status.json").unlink(missing_ok=True)
        recs.update(rid, notified=None, edit_status=None, edit_error=None, edit_info=None)
        jobs.update(job["id"], status="queued", error=None, started=None, finished=None, returncode=None,
                    queued_at=time.time())
        worker.wake.set()
        return view(own(rid, u))

    @app.post("/bot/recordings/{rid}/message")
    def message(rid: str, body: Message, u: dict = Depends(person)):
        own(rid, u)
        recs.update(rid, bot_msg=body.message_id)
        return {}

    @app.get("/bot/recordings/{rid}/transcript")
    def transcript(rid: str, u: dict = Depends(person)):
        rec = own(rid, u)
        job = job_of(rec)
        p = Path(job["out_dir"]) / "transcript.txt" if job and recs.state(rec, job) == "done" else None
        if p is None or not p.exists():
            raise HTTPException(409, "not_ready")
        return PlainTextResponse(p.read_text(encoding="utf-8"))

    @app.post("/bot/recordings/{rid}/share")
    def share(rid: str, body: Share, u: dict = Depends(person)):
        rec = own(rid, u)
        email = norm_email(body.email)
        if email is None:
            raise HTTPException(422, "bad_email")
        if email == u["name"]:
            raise HTTPException(422, "own_email")
        job = job_of(rec)
        state = recs.state(rec, job)
        if state in ("failed", "cancelled", "edit_failed"):
            raise HTTPException(409, "not_ready")
        if recs.share_count(u["name"]) >= 100:  # a day
            raise HTTPException(429, "too_many")
        recs.add_share(rid, email, u["name"])
        done = bool(job) and state == "done"
        if done:
            deliver_shares(rec, job, recs, jobs)
        return {"email": email, "ready": done}  # the same answer whether the person has an account or not

    # ---- files ---------------------------------------------------------------------------
    @app.post("/bot/files", status_code=201)
    async def upload(request: Request, u: dict = Depends(person)):
        q = await run_in_threadpool(quota, u)
        if q["limit_hours"] and q["used_hours"] >= q["limit_hours"]:
            raise HTTPException(429, "quota")
        if q["limit_hours"] and q["queued"] >= MAX_QUEUED:
            raise HTTPException(429, "queue_full")
        name = unquote(request.headers.get("x-file-name", ""))[:200]
        # X-RT-Terms: the list for this file (URL-encoded name, "" = none); without it the default list
        tname = unquote(request.headers["x-rt-terms"]) if "x-rt-terms" in request.headers else \
            (await run_in_threadpool(users.get_settings, u["name"])).get("terms")
        words = settings.default_terms if tname is None else None  # "" = none
        if tname:
            tname = await run_in_threadpool(terms_choice, users, u["name"], tname)
            words = await run_in_threadpool(users.terms_get, u["name"], tname)
        try:
            rec = await run_in_threadpool(recs.create_upload, u["name"], _title(name))
        except RecError as e:
            raise HTTPException(e.status, "no_space")
        d = recs.dir(rec["id"])
        ok = False
        try:
            n = 0
            with open(d / "upload.bin", "wb") as f:
                async for part in request.stream():
                    n += len(part)
                    if n > MAX_FILE:
                        raise HTTPException(413, "too_big")
                    f.write(part)
            res = await run_in_threadpool(finish_upload, rec, u, words)
            ok = True
            return res
        except RecError as e:
            raise HTTPException(e.status, e.detail)
        finally:
            if not ok:
                recs.delete(rec["id"])

    def finish_upload(rec: dict, u: dict, words: str | None = None) -> dict:
        d = recs.dir(rec["id"])
        out = d / "recording.mka"
        seconds = extract_audio(d / "upload.bin", out, MAX_UPLOAD_S)
        (d / "upload.bin").unlink(missing_ok=True)
        s = users.get_settings(u["name"])
        job = jobs.create(out, (rec["title"] or "upload") + ".mka", {"mode": "headless", "langs": s["langs"]}, user=u["name"],
                          terms=words)
        recs.transition(rec["id"], "uploading", "queued", job_id=job["id"], duration=seconds)
        recs.add_usage(u["name"], seconds)
        worker.wake.set()
        return view(recs.get(rec["id"]))

    # ---- events --------------------------------------------------------------------------
    @app.get("/bot/events")
    async def events(request: Request, wait: float = Query(WAIT_S, ge=0, le=WAIT_S)):
        end = time.time() + wait
        while True:
            rows = await run_in_threadpool(recs.due_events)
            if rows:
                out, dead = [], []
                for e in rows:
                    to = e["data"].pop("to", None)
                    if to is None:
                        t = await run_in_threadpool(users.telegram_of, e["user"])
                        to = [t] if t else []
                    (out if to else dead).append({**e, "to": to})
                if dead:  # nobody to tell: the person does not use the bot
                    await run_in_threadpool(recs.ack_events, [e["id"] for e in dead])
                if out:
                    return out
            if time.time() >= end or await request.is_disconnected():
                return []
            await asyncio.sleep(1)

    @app.post("/bot/events")
    def add_event(body: Event, tg: int = Depends(telegram)):
        recs.emit(body.event, to=[tg], due=time.time() + body.after, **body.data)
        return {}

    @app.post("/bot/events/ack")
    def ack(ids: list[int] = Body(..., max_length=500)):
        recs.ack_events(ids)
        return {}

    # ---- the owner's panel: counts only, no titles and no texts ---------------------------
    @app.get("/bot/admin")
    def panel(_: int = Depends(admin)):
        stats = recs.user_stats()
        disk = shutil.disk_usage(settings.data_dir)
        return {"signups": users.signups(),
                "users": [{**p, **stats.get(p["name"], {"recordings": 0, "hours": 0.0})} for p in users.people()],
                "queued": jobs.count("queued"), "running": jobs.count("running"),
                "editor": {"waiting": recs.edits_waiting(), "usd": round(recs.editor_spend(), 2),
                           "limit_usd": settings.editor_monthly_usd} if recs.editing else None,
                "disk_free_gb": round(disk.free / 1e9, 1), "disk_total_gb": round(disk.total / 1e9, 1)}

    @app.post("/bot/admin/signups/{who}")
    def decide(who: int, body: Decision, _: int = Depends(admin)):
        try:
            email = users.approve(who) if body.approve else users.reject(who)
        except AuthError as e:
            raise HTTPException(e.status, e.detail)
        recs.emit("account_approved" if body.approve else "account_rejected", to=[who])
        return {"email": email}

    @app.post("/bot/admin/users")
    def switch(body: UserSwitch, tg: int = Depends(admin)):
        if users.telegram_of(body.name) == tg:
            raise HTTPException(409, "yourself")
        try:
            users.set_disabled(body.name, body.disabled)
        except ValueError:
            raise HTTPException(404, "not_found")
        return {}


def _json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _title(file_name: str) -> str | None:
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", file_name.replace("\\", "/").rsplit("/", 1)[-1])
    return " ".join("".join(c if c.isprintable() else " " for c in stem).split())[:80] or None
