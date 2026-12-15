"""Background thread: assembles finished recordings into pipeline jobs, finishes recordings the
extension abandoned, completes interrupted deletions, and deletes everything older than
RT_RETENTION_DAYS (default 14)."""

from __future__ import annotations

import shutil
import sys
import threading
import time
import traceback

from .config import settings
from .jobs import JobStore, Worker, edit_lock
from .notify import Notifier, recording_payload
from .recordings import ABANDONED, MISSING_WAIT, STALE_RECEIVING, RecError, RecordingStore, assemble, max_volume
from .users import UserStore

RETENTION_EVERY = 3600.0
ASSEMBLY_TRIES = 5  # an unexpected error (disk full, ffmpeg killed) may pass
SILENT_DB = -50.0  # max volume below this: nothing but silence was recorded


def purge_recording(rec: dict, recs: RecordingStore, jobs: JobStore, worker: Worker) -> bool:
    """Remove a recording marked `deleting` with its job. False = the pipeline is still stopping;
    the record stays and the housekeeper tries again."""
    jid = rec["job_id"]
    if jid:
        if jobs.get(jid):
            worker.cancel(jid)
        if not worker.wait_released(jid):
            return False
        with edit_lock(jid):
            shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
            jobs.delete(jid)
    recs.delete(rec["id"])
    return True


def deliver_shares(rec: dict, job: dict, recs: RecordingStore, jobs: JobStore) -> None:
    """Everybody the finished recording was shared with gets a copy of their own."""
    for s in recs.open_shares(rec["id"]):
        jid = jobs.copy_done(job, s["email"], job["input_name"] or "copy")
        rid = recs.create_copy(recs.get(rec["id"]) or rec, s["email"], s["by_user"], jid)
        recs.share_done(rec["id"], s["email"])
        if rid is None:  # they have this transcript already
            shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
            jobs.delete(jid)
        else:
            recs.emit("transcript_ready", s["email"], recording_id=rid, shared_by=s["by_user"])


class Housekeeper(threading.Thread):
    def __init__(self, jobs: JobStore, worker: Worker, recs: RecordingStore, users: UserStore,
                 notifier: Notifier | None = None):
        super().__init__(daemon=True, name="rt-housekeeper")
        self.jobs, self.worker, self.recs, self.users = jobs, worker, recs, users
        self.notifier = notifier or Notifier(url="")
        self.editor = None  # editor.service.Editor, if RT_EDITORS is set
        self.wake = threading.Event()
        self.stop_evt = threading.Event()
        self._last_retention = 0.0
        self._tries: dict[str, int] = {}

    def tell(self, event: str, rec: dict, **extra) -> None:
        """Webhook (if configured) and the event list of the Telegram bot."""
        self.notifier.emit(event, **recording_payload(rec, **extra))
        self.recs.emit(event, rec["user"], recording_id=rec["id"], **extra)

    def run(self) -> None:
        while not self.stop_evt.is_set():
            try:
                self.tick()
            except Exception:
                traceback.print_exc()
            self.wake.wait(15.0)
            self.wake.clear()

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        for rec in self.recs.with_status("receiving", "assembling", "queued", "deleting", "uploading"):
            if self.stop_evt.is_set():
                return
            try:  # one bad recording must not stop the others or the retention
                self._step(rec, now)
                self._tries.pop(rec["id"], None)
            except Exception as e:
                traceback.print_exc()
                n = self._tries[rec["id"]] = self._tries.get(rec["id"], 0) + 1
                if rec["status"] in ("receiving", "assembling") and n >= ASSEMBLY_TRIES:
                    self._tries.pop(rec["id"])
                    self._fail(rec, f"cannot assemble the recording ({type(e).__name__})")
        if now - self._last_retention >= RETENTION_EVERY:
            self._last_retention = now
            self.retention(now)

    def _step(self, rec: dict, now: float) -> None:
        rid = rec["id"]
        if rec["status"] == "deleting":
            purge_recording(rec, self.recs, self.jobs, self.worker)
            return
        if rec["status"] == "uploading":
            if rec["created"] < now - 3600:  # the server stopped in the middle of an upload
                self.recs.delete(rid)
            return
        if rec["status"] == "receiving":
            if (rec["last_chunk"] or rec["created"]) >= now - STALE_RECEIVING:
                return
            if not self.recs.transition(rid, "receiving", "assembling", finish_at=now - MISSING_WAIT,
                                        warnings=rec["warnings"] + [ABANDONED]):
                return
            rec = self.recs.get(rid)
            if rec is None or rec["status"] != "assembling":
                return
        if rec["status"] == "assembling":
            # by number, not by count: a stray packet must not stand in for a missing one
            complete = rec["chunks_expected"] is not None and \
                set(range(rec["chunks_expected"])) <= set(self.recs.present(rid))
            if complete or (rec["finish_at"] or now) <= now - MISSING_WAIT:
                self.assemble(rec)
            return
        job = self.jobs.get(rec["job_id"]) if rec["job_id"] else None
        if job is None:  # purged through /jobs: without this the audio would never expire
            self.recs.transition(rid, "queued", "failed", error="its transcription job was deleted",
                                 finished=now)
        elif job["status"] in ("done", "failed"):
            state = "failed" if job["status"] == "failed" else self._edited(rec)
            if state is None or rec["notified"] == state:
                return
            # marked afterwards: a crash in between repeats the message instead of losing it
            if state == "done":
                self.tell("transcript_ready", rec)
                deliver_shares(rec, job, self.recs, self.jobs)
            elif state == "edit_failed":
                self.tell("edit_failed", rec)
            else:
                self.notifier.emit("failed", **recording_payload(rec, stage="transcription",
                                                                 error=(job["error"] or "")[-300:]))
                self.recs.emit("failed", rec["user"], recording_id=rid)
            self.recs.set_notified(rec, state)

    def _edited(self, rec: dict) -> str | None:
        """A recognised recording: hand it to the editor; "done" or "edit_failed" when that is over."""
        st = rec["edit_status"]
        if self.editor is None:
            if st in ("pending", "running"):  # editing was switched off meanwhile: the text goes out as it is
                self.recs.edit_move(rec, ("pending", "running"), None)
                self.wake.set()
                return None
        elif st is None and rec["notified"] != "done":
            self.recs.edit_move(rec, (None,), "pending")
            self.editor.wake.set()
            return None
        elif st in ("pending", "running"):
            self.editor.wake.set()
            return None
        return "edit_failed" if st == "failed" else "done"

    def _fail(self, rec: dict, error: str) -> None:
        if self.recs.transition(rec["id"], "assembling", "failed", error=error, finished=time.time()):
            self.tell("failed", rec, stage="assembly", error=error)

    def assemble(self, rec: dict) -> None:
        rid = rec["id"]
        d = self.recs.dir(rid)
        out = d / "recording.webm"
        try:
            info = assemble(d / "chunks", out, rec["chunks_expected"])
        except RecError as e:
            self._fail(rec, e.detail)
            return
        warnings = list(rec["warnings"])
        if info["gaps"]:
            warnings.append(f"missing_packets:{len(info['gaps'])}")
        if info["cut"]:
            warnings.append("cut_at_limit")
        vol = max_volume(out)
        if vol is not None and vol < SILENT_DB:
            warnings.append("silent_recording")
        opts = {**self.users.get_settings(rec["user"]), **rec["options"]}
        opts = {k: v for k, v in opts.items() if k in ("mode", "langs", "lang", "speakers", "llm")}
        # a user's stored setting may be older than the switch to Modal; and no text is edited twice
        if settings.remote or self.editor:
            opts["mode"] = "headless"
        name = f"{rec['platform']}-{time.strftime('%Y%m%d-%H%M', time.localtime(rec['created']))}.webm"
        # the list chosen when the recording started ("" = none, None = the server's default terms;
        # older recordings: the user's default list)
        tname = rec["options"].get("terms", self.users.get_settings(rec["user"]).get("terms"))
        if tname is None:
            words = settings.default_terms
        else:
            words = self.users.terms_get(rec["user"], tname) if tname else None  # deleted since: no terms
        job = self.jobs.create(out, name, opts, user=rec["user"], terms=words)
        if not self.recs.transition(rid, "assembling", "queued", job_id=job["id"], duration=info["duration"],
                                    warnings=warnings):
            # deleted while ffmpeg ran: nothing of it may stay, the new job included
            self.recs.update(rid, job_id=job["id"])  # no-op if the record is gone already
            purge_recording({**rec, "job_id": job["id"]}, self.recs, self.jobs, self.worker)
            return
        # only now: after a crash before this point the recording is assembled again. Without the
        # client's finish the packets stay (until the recording expires): more may still come.
        if ABANDONED not in warnings:
            shutil.rmtree(d / "chunks", ignore_errors=True)
        self.worker.wake.set()
        rec = {**rec, "job_id": job["id"], "duration": info["duration"]}
        self.recs.add_usage(rec["user"], info["duration"])
        self.tell("recording_ready", rec, warnings=warnings)
        if "silent_recording" in warnings:
            self.notifier.emit("silent_recording", **recording_payload(rec))

    def _tell_expiring(self, now: float, days: float) -> None:
        """One message per person about everything that will be deleted within a day."""
        soon: dict[str, list[str]] = {}
        for rec in self.recs.with_status("queued"):
            if rec["expiry_told"] or not self.recs.events_on:
                continue
            job = self.jobs.get(rec["job_id"]) if rec["job_id"] else None
            ended = self.recs.ended(rec, job)
            if ended and job["status"] == "done" and ended + days * 86400 - now < 86400:
                soon.setdefault(rec["user"], []).append(rec["id"])
        for user, ids in soon.items():
            if self.users.get_settings(user)["notify_expiry"]:
                self.recs.emit("expiring", user, count=len(ids))
            for rid in ids:
                self.recs.update(rid, expiry_told=1)

    def retention(self, now: float) -> None:
        self.users.prune()
        days = settings.retention_days
        if days <= 0:
            self.recs.set_meta("retention_since", None)
            return
        # Jobs made through /jobs (MCP, skill) lived forever before retention existed: their time
        # counts from the first start with retention on, so an upgrade does not delete them at once.
        since = self.recs.meta("retention_since")
        if since is None:
            since = str(now)
            self.recs.set_meta("retention_since", since)
        self.recs.prune_events(now - 7 * 86400)
        self._tell_expiring(now, days)
        cutoff = now - days * 86400
        local = float(since) < cutoff
        n_rec = n_job = 0
        for rec in self.recs.with_status("queued", "failed"):
            job = self.jobs.get(rec["job_id"]) if rec["job_id"] else None
            ended = (job and job["status"] in ("done", "failed", "cancelled") and (job["finished"] or job["created"])) \
                or (rec["status"] == "failed" and (rec["finished"] or rec["created"]))
            if ended and ended < cutoff:
                marked = self.recs.mark_deleting(rec["id"])
                n_rec += bool(marked and purge_recording(marked, self.recs, self.jobs, self.worker))
        for jid in self.jobs.finished_before(cutoff, local):
            if self.jobs.delete_expired(jid, cutoff, local):
                shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
                n_job += 1
        if n_rec or n_job:
            print(f"rt-server: retention ({days:g} days): deleted {n_rec} recordings, {n_job} jobs",
                  file=sys.stderr, flush=True)
