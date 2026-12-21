"""What a person may do with their own recordings, for the MCP tools of their agent (mcp_tools.py;
design: docs/design/mcp.md, section 5). The same rules as the bot (bot_api.py) and the public API:

- a person sees only their own recordings, addressed by the short code the bot shows; a copy
  somebody shared with them is theirs to read and delete, not to recognise again;
- the transcript is given out only when the recording is "done": while the server's editor works
  on it nobody gets the raw recognition (decision 3 of docs/design/transcript-editor.md);
- uploads, reruns and the monthly quota work as for a file sent to the bot.

Errors are ServiceError(status, detail). Synchronous: async callers run it in a worker thread."""

from __future__ import annotations

import json
import re
import secrets
import time
from pathlib import Path
from typing import Literal

from .config import settings
from .housekeeping import purge_recording
from .jobs import JobStore, Worker, drop_remote_call
from .recordings import RecError, RecordingStore, extract_audio
from . import terms as job_terms
from .service import ADMIN, Jobs, Rerun, ServiceError, paginate, validate
from .users import AuthError, Principal, UserStore, _h

UPLOAD_TTL = 15 * 60             # s a one-time upload address lives
MAX_UPLOAD = 200 * 1024 * 1024   # an agent's file: an hour of meeting video or audio fits
MAX_UPLOAD_S = 4 * 3600          # audio length, as for the bot
MAX_QUEUED = 3                   # unfinished uploads per person (with a quota), as for the bot
PAGE = 20                        # recordings in one list call
STAGES = ("queued", "extract", "preprocess", "diarize", "asr", "outputs", "local_edit", "done")


def _err(e: RecError | AuthError) -> ServiceError:
    return ServiceError(e.status, e.detail)


class People:
    def __init__(self, users: UserStore, recs: RecordingStore, jobs: JobStore, worker: Worker, wake,
                 admin_jobs: Jobs):
        self.users, self.recs, self.jobs, self.worker, self.wake = users, recs, jobs, worker, wake
        self.admin_jobs = admin_jobs  # rerun of a recording's job (the person's own file)
        with users._conn() as c:  # one-time upload addresses, in users.sqlite next to the sessions
            c.execute("create table if not exists upload_tokens(hash text primary key, user text, title text, "
                      "terms text, exp real)")

    # ------------------------------------------------------------------ helpers
    def _rec(self, p: Principal, code: str) -> dict:
        try:
            return self.recs.by_code(code, p.user)
        except RecError as e:
            raise ServiceError(404, f"no recording with the code {code!r} in this account") from e

    def _job(self, rec: dict) -> dict | None:
        return self.jobs.get(rec["job_id"]) if rec["job_id"] else None

    def view(self, rec: dict, detail: bool = False) -> dict:
        job = self._job(rec)
        status = self.recs.state(rec, job)
        ended = self.recs.ended(rec, job)
        v = {k: rec[k] for k in ("code", "title", "origin", "platform", "shared_by", "created", "duration")}
        v.update(status=status, expires_at=ended + settings.retention_days * 86400
                 if ended and settings.retention_days > 0 else None)
        if status == "receiving":
            v["duration"] = (rec["last_chunk"] or rec["created"]) - rec["created"]
        if status == "queued" and job:
            v["queue_position"] = self.jobs.queue_position(job["id"])
        if status == "transcribing":
            v["stage"] = _json(Path(job["out_dir"]) / "pipeline_status.json").get("stage")
        if status in ("failed", "edit_failed"):
            v["error"] = "editing failed" if status == "edit_failed" else "transcription failed"
        v["can_retry"] = status in ("failed", "cancelled", "edit_failed") and rec["origin"] != "shared"
        if detail and status == "done":
            t = _json(Path(job["out_dir"]) / "transcript.json")
            v["speakers"] = t.get("speakers")
            v["languages"] = sorted({x for u in t.get("utterances", []) for x in str(u.get("lang", "")).split("+") if x})
        return v

    def _quota(self, p: Principal) -> dict:
        exempt = p.admin or self.users.telegram_of(p.user) in settings.bot_admins
        limit = 0 if exempt else settings.quota_hours
        return {"used_hours": round(self.recs.used_seconds(p.user) / 3600, 2), "limit_hours": limit}

    def _check_quota(self, p: Principal, uploads: bool = False) -> None:
        q = self._quota(p)
        if q["limit_hours"] and q["used_hours"] >= q["limit_hours"]:
            raise ServiceError(429, f"the limit of {q['limit_hours']:g} hours a month is used up")
        if uploads and q["limit_hours"] and self.recs.unfinished_uploads(p.user) >= MAX_QUEUED:
            raise ServiceError(429, f"at most {MAX_QUEUED} files in processing at a time")

    def _terms_name(self, p: Principal, name: str) -> str:
        try:
            return job_terms.check_name(name)
        except job_terms.TermsError as e:
            raise ServiceError(422, str(e)) from e

    def _terms_text(self, p: Principal, name: str | None) -> str | None:
        """The text of the person's list `name`; "" = none wanted; None = their default list
        (or the server's default terms when they have none)."""
        if name is None:
            name = self.users.get_settings(p.user).get("terms")
            if not name:
                return settings.default_terms
        if name == "":
            return ""
        body = self.users.terms_get(p.user, self._terms_name(p, name))
        if body is None:
            raise ServiceError(422, f"no terms list {name!r}")
        return body

    # ------------------------------------------------------------------ who
    def me(self, p: Principal) -> dict:
        s = self.users.get_settings(p.user)
        return {"user": p.user, "role": p.role, "default_terms": s.get("terms"), "quota": self._quota(p),
                "retention_days": settings.retention_days, "max_upload_mb": MAX_UPLOAD // (1024 * 1024)}

    # ------------------------------------------------------------------ recordings
    def list(self, p: Principal, filter: Literal["all", "active", "shared"] = "all", offset: int = 0,
             limit: int = PAGE) -> dict:
        offset, limit = max(offset, 0), min(max(limit, 1), 100)
        rows, total = self.recs.page(p.user, filter, offset, limit)
        end = offset + len(rows)
        return {"items": [self.view(r) for r in rows], "total": total, "offset": offset,
                "next_offset": end if end < total else None}

    def get(self, p: Principal, code: str) -> dict:
        return self.view(self._rec(p, code), detail=True)

    def progress(self, p: Principal, code: str) -> tuple[dict, float, str]:
        """(view, stage number of len(STAGES) - 1, message) for waiting with progress."""
        v = self.get(p, code)
        st = v["status"]
        if st in ("receiving", "assembling", "uploading"):
            return v, 0, {"receiving": "still recording", "assembling": "assembling the recording",
                           "uploading": "receiving the file"}[st]
        if st == "queued":
            return v, 0, f"queued, {v.get('queue_position') or 0} job(s) ahead"
        if st == "transcribing":
            n = STAGES.index(v["stage"]) if v.get("stage") in STAGES else 1
            return v, n, v.get("stage") or "starting"
        if st == "editing":
            return v, len(STAGES) - 2, "the server's editor is correcting the text"
        return v, len(STAGES) - 1, st

    def transcript(self, p: Principal, code: str, format: Literal["md", "txt", "srt", "json"] = "md",
                   offset: int = 0, limit: int | None = None) -> dict:
        rec = self._rec(p, code)
        job = self._job(rec)
        state = self.recs.state(rec, job)
        if not job or state != "done":
            raise ServiceError(409, f"transcript not ready (the recording is {state})")
        if format not in ("md", "txt", "srt", "json"):
            raise ServiceError(422, f"format: one of md, txt, srt, json (not {format!r})")
        f = Path(job["out_dir"]) / f"transcript.{format}"
        if not f.exists():
            raise ServiceError(404, "transcript file missing")
        text = f.read_text(encoding="utf-8")
        if format == "json":
            v = json.loads(text)
            v.pop("source", None)  # a server path
        else:
            v = text
        return {"code": rec["code"], **paginate(v, format, offset, limit)}

    def whole_transcript(self, p: Principal, code: str) -> str:
        """The whole markdown, for the resource: page by page, joined."""
        parts, offset = [], 0
        while offset is not None:
            page = self.transcript(p, code, "md", offset, None)
            parts.append(page["text"])
            offset = page["next_offset"]
        return "\n\n".join(x for x in parts if x)

    def retry(self, p: Principal, code: str) -> dict:
        """Edit again after edit_failed (the recognition stays), or recognise again after a failure."""
        rec = self._rec(p, code)
        if rec["origin"] == "shared":
            raise ServiceError(409, "a shared copy cannot be processed again (ask its owner)")
        job = self._job(rec)
        state = self.recs.state(rec, job)
        if job and state == "edit_failed":
            self.recs.edit_retry(rec)
            self.wake.set()
        elif job and job["status"] in ("failed", "cancelled"):
            drop_remote_call(job["out_dir"])
            (Path(job["out_dir"]) / "pipeline_status.json").unlink(missing_ok=True)
            self.recs.update(rec["id"], notified=None, edit_status=None, edit_error=None, edit_info=None)
            self.jobs.update(job["id"], status="queued", error=None, started=None, finished=None, returncode=None,
                             queued_at=time.time())
            self.worker.wake.set()
        else:
            raise ServiceError(409, f"only a failed recording can be retried (it is {state})")
        return self.get(p, code)

    def rerun(self, p: Principal, code: str, terms: str | None = None, speakers: int | None = None,
              lang: str | None = None, langs: str | None = None) -> dict:
        """Recognise a finished recording again with other terms or options. The new text is
        edited again (if the server edits), earlier edits are set aside."""
        rec = self._rec(p, code)
        if rec["origin"] == "shared":
            raise ServiceError(409, "a shared copy cannot be recognised again (ask its owner)")
        job = self._job(rec)
        state = self.recs.state(rec, job)
        if not job or state not in ("done", "failed", "cancelled", "edit_failed"):
            raise ServiceError(409, f"the recording is {state}: wait until it is processed")
        if not Path(job["input"]).exists():
            raise ServiceError(409, "the audio of this recording is gone")
        self._check_quota(p)
        opts = {k: v for k, v in {"speakers": speakers, "lang": lang, "langs": langs}.items() if v is not None}
        words = None if terms is None else self._terms_text(p, terms)
        body = {"terms": words} if words is not None else {}
        if opts:
            body["options"] = opts
        if not body:
            raise ServiceError(422, "give terms (a list name, \"\" = none) or an option: speakers, lang, langs")
        self.admin_jobs.rerun(ADMIN, job["id"], validate(Rerun, body))
        self.recs.update(rec["id"], notified=None)
        self.recs.add_usage(p.user, rec["duration"])
        return self.get(p, code)

    def cancel(self, p: Principal, code: str) -> dict:
        rec = self._rec(p, code)
        job = self._job(rec)
        if not job or job["status"] not in ("queued", "running"):
            raise ServiceError(409, f"nothing to cancel (the recording is {self.recs.state(rec, job)})")
        self.worker.cancel(job["id"])
        return self.get(p, code)

    def delete(self, p: Principal, code: str) -> dict:
        rec = self._rec(p, code)
        gone = self.recs.mark_deleting(rec["id"])
        if gone is not None and not purge_recording(gone, self.recs, self.jobs, self.worker):
            self.wake.set()  # what cannot be removed yet is left to the housekeeper
        return {"code": rec["code"], "deleted": True}

    # ------------------------------------------------------------------ uploads
    def new_upload(self, p: Principal, file_name: str = "", terms: str | None = None) -> dict:
        """A one-time address for the agent to send one file to (PUT, 15 minutes)."""
        self._check_quota(p, uploads=True)
        if terms:
            self._terms_name(p, terms)
            if self.users.terms_get(p.user, terms) is None:
                raise ServiceError(422, f"no terms list {terms!r}")
        token = secrets.token_urlsafe(32)
        exp = time.time() + UPLOAD_TTL
        with self.users._tx() as c:
            c.execute("delete from upload_tokens where exp<?", (time.time(),))
            if c.execute("select count(*) from upload_tokens where user=?", (p.user,)).fetchone()[0] >= 5:
                raise ServiceError(429, "at most 5 open upload addresses at a time")
            c.execute("insert into upload_tokens values(?,?,?,?,?)", (_h(token), p.user, _title(file_name), terms, exp))
        url = f"{settings.public_url}/uploads/{token}"
        return {"upload_url": url, "expires_at": exp, "max_bytes": MAX_UPLOAD,
                "how": f"curl -sS --fail-with-body -T <file> '{url}'  (one file, once; the answer has the "
                       "recording's code)"}

    def take_upload(self, token: str) -> dict | None:
        """The upload this token was made for (and the token is spent), or None."""
        with self.users._tx() as c:
            r = c.execute("select t.* from upload_tokens t join users u on u.name=t.user where t.hash=? and t.exp>? "
                          "and u.disabled=0", (_h(token), time.time())).fetchone()
            c.execute("delete from upload_tokens where hash=?", (_h(token),))
        return dict(r) if r else None

    def start_upload(self, up: dict, length: int | None) -> dict:
        """The recording a taken upload goes into; its file is written to upload_path()."""
        if length is not None and length > MAX_UPLOAD:
            raise ServiceError(413, f"the file is larger than {MAX_UPLOAD // (1024 * 1024)} MB")
        self._check_quota(Principal(up["user"], "user"), uploads=True)
        try:
            return self.recs.create_upload(up["user"], up["title"])
        except RecError as e:
            raise _err(e) from e

    def upload_path(self, rec: dict) -> Path:
        return self.recs.dir(rec["id"]) / "upload.bin"

    def finish_upload(self, up: dict, rec: dict) -> dict:
        """Queue the received file, as a file sent to the bot. On an error the recording is removed."""
        p = Principal(up["user"], "user")
        d = self.recs.dir(rec["id"])
        ok = False
        try:
            if not (d / "upload.bin").exists() or (d / "upload.bin").stat().st_size == 0:
                raise ServiceError(422, "empty file")
            out = d / "recording.mka"
            try:
                seconds = extract_audio(d / "upload.bin", out, MAX_UPLOAD_S)
            except RecError as e:
                raise _err(e) from e
            (d / "upload.bin").unlink(missing_ok=True)
            words = self._terms_text(p, up["terms"])
            s = self.users.get_settings(p.user)
            job = self.jobs.create(out, (rec["title"] or "upload") + ".mka", {"mode": "headless", "langs": s["langs"]},
                                   user=p.user, terms=words or None)
            self.recs.transition(rec["id"], "uploading", "queued", job_id=job["id"], duration=seconds)
            self.recs.add_usage(p.user, seconds)
            self.worker.wake.set()
            self.recs.emit("recording_started", p.user, recording_id=rec["id"])
            ok = True
        finally:
            if not ok:
                self.recs.delete(rec["id"])
        return self.view(self.recs.get(rec["id"]))

    def drop_upload(self, rec: dict) -> None:
        self.recs.delete(rec["id"])

    # ------------------------------------------------------------------ terms lists
    def terms_lists(self, p: Principal) -> list[dict]:
        return self.users.terms_lists(p.user)

    def terms_get(self, p: Principal, name: str) -> str:
        body = self.users.terms_get(p.user, self._terms_name(p, name))
        if body is None:
            raise ServiceError(404, f"no terms list {name!r}")
        return body

    def terms_put(self, p: Principal, name: str, text: str) -> dict:
        name = self._terms_name(p, name)
        if len(text.encode()) > job_terms.MAX_BYTES:
            raise ServiceError(413, f"terms: at most {job_terms.MAX_BYTES // 1024} KB")
        try:
            body = job_terms.clean(text)
            self.users.terms_put(p.user, name, body)
        except job_terms.TermsError as e:
            raise ServiceError(422, str(e)) from e
        except ValueError as e:
            raise ServiceError(409, str(e)) from e
        return next(x for x in self.users.terms_lists(p.user) if x["name"] == name)

    def terms_delete(self, p: Principal, name: str) -> dict:
        if not self.users.terms_delete(p.user, self._terms_name(p, name)):
            raise ServiceError(404, f"no terms list {name!r}")
        return {"name": name, "deleted": True}

    def set_default_terms(self, p: Principal, name: str) -> dict:
        """The list new recordings use ("" = none)."""
        if name:
            name = self._terms_name(p, name)
            if self.users.terms_get(p.user, name) is None:
                raise ServiceError(422, f"no terms list {name!r}")
        s = self.users.update_settings(p.user, {"terms": name or None})
        return {"default_terms": s.get("terms")}


def _json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _title(file_name: str) -> str | None:
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", (file_name or "").replace("\\", "/").rsplit("/", 1)[-1])
    return " ".join("".join(c if c.isprintable() else " " for c in stem).split())[:80] or None

