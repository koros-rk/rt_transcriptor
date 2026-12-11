"""Background thread: assembles finished recordings into pipeline jobs, finishes recordings the
extension abandoned, and deletes everything older than RT_RETENTION_DAYS (default 14)."""

from __future__ import annotations

import shutil
import threading
import time
import traceback

from .config import settings
from .jobs import JobStore, Worker
from .notify import Notifier, recording_payload
from .recordings import MISSING_WAIT, STALE_RECEIVING, RecError, RecordingStore, assemble, max_volume
from .users import UserStore

RETENTION_EVERY = 3600.0
SILENT_DB = -50.0  # max volume below this: nothing but silence was recorded


class Housekeeper(threading.Thread):
    def __init__(self, jobs: JobStore, worker: Worker, recs: RecordingStore, users: UserStore,
                 notifier: Notifier | None = None):
        super().__init__(daemon=True, name="rt-housekeeper")
        self.jobs, self.worker, self.recs, self.users = jobs, worker, recs, users
        self.notifier = notifier or Notifier(url="")
        self.wake = threading.Event()
        self.stop_evt = threading.Event()
        self._last_retention = 0.0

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
        for rec in self.recs.list(None, limit=1000):
            if rec["status"] == "receiving" and (rec["last_chunk"] or rec["created"]) < now - STALE_RECEIVING:
                self.recs.update(rec["id"], status="assembling", finish_at=now - MISSING_WAIT,
                                 warnings=rec["warnings"] + ["not_finished_by_client"])
                rec = self.recs.get(rec["id"])
            if rec["status"] == "assembling":
                complete = rec["chunks_expected"] is not None and \
                    len(self.recs.present(rec["id"])) >= rec["chunks_expected"]
                if complete or (rec["finish_at"] or now) <= now - MISSING_WAIT:
                    self.assemble(rec)
            elif rec["status"] == "queued" and rec["job_id"]:
                job = self.jobs.get(rec["job_id"])
                st = job and job["status"]
                if st in ("done", "failed") and rec.get("notified") != st:
                    self.recs.update(rec["id"], notified=st)
                    if st == "done":
                        self.notifier.emit("transcript_ready", **recording_payload(rec))
                    else:
                        self.notifier.emit("failed", **recording_payload(rec, stage="transcription",
                                                                         error=(job["error"] or "")[-300:]))
        if now - self._last_retention >= RETENTION_EVERY:
            self._last_retention = now
            self.retention(now)

    def assemble(self, rec: dict) -> None:
        rid = rec["id"]
        d = self.recs.dir(rid)
        out = d / "recording.webm"
        try:
            info = assemble(d / "chunks", out, rec["chunks_expected"])
        except RecError as e:
            self.recs.update(rid, status="failed", error=e.detail, finished=time.time())
            self.notifier.emit("failed", **recording_payload(rec, stage="assembly", error=e.detail))
            return
        warnings = list(rec["warnings"])
        if info["gaps"]:
            warnings.append(f"missing_packets:{len(info['gaps'])}")
        vol = max_volume(out)
        if vol is not None and vol < SILENT_DB:
            warnings.append("silent_recording")
        shutil.rmtree(d / "chunks", ignore_errors=True)
        opts = {**self.users.get_settings(rec["user"]), **rec["options"]}
        opts = {k: v for k, v in opts.items() if k in ("mode", "langs", "lang", "speakers", "llm")}
        name = f"{rec['platform']}-{time.strftime('%Y%m%d-%H%M', time.localtime(rec['created']))}.webm"
        job = self.jobs.create(out, name, opts, user=rec["user"])
        self.recs.update(rid, status="queued", job_id=job["id"], duration=info["duration"], warnings=warnings)
        self.worker.wake.set()
        rec = self.recs.get(rid)
        self.notifier.emit("recording_ready", **recording_payload(rec, warnings=warnings))
        if "silent_recording" in warnings:
            self.notifier.emit("silent_recording", **recording_payload(rec))

    def retention(self, now: float) -> None:
        self.users.prune()
        days = settings.retention_days
        if days <= 0:
            return
        cutoff = now - days * 86400
        for rec in self.recs.list(None, limit=100000):
            job = self.jobs.get(rec["job_id"]) if rec["job_id"] else None
            ended = (job and job["status"] in ("done", "failed", "cancelled") and (job["finished"] or job["created"])) \
                or (rec["status"] == "failed" and (rec["finished"] or rec["created"]))
            if ended and ended < cutoff:
                self.recs.delete(rec["id"])
        for jid in self.jobs.finished_before(cutoff):
            if self.worker.current and self.worker.current[0] == jid:
                continue
            shutil.rmtree(settings.jobs_dir / jid, ignore_errors=True)
            self.jobs.delete(jid)
