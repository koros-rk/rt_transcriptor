"""Job store (SQLite) and a single worker that runs the pipeline CLI per job.

One job at a time: the pipeline uses the whole GPU / unified memory. Each job runs in its
own process (`rt-transcribe`), so a crash or OOM never takes the server down.

Job folder: <data>/jobs/<id>/  input/<file> (uploads)  out/ (pipeline output)  pipeline.log
            terms.txt (the job's domain terms, --terms; kept for reruns)
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .config import settings
from .proc import ProcTree, command_line, kill_stale, popen_kwargs
from . import terms as job_terms

STATUSES = ("queued", "running", "done", "failed", "cancelled")
KILL_GRACE_S = 15  # SIGTERM -> SIGKILL of the job's process group

# option name -> CLI flag (None = boolean flag)
FLAGS = {
    "mode": "--mode", "llm": "--llm", "model": "--model", "lang": "--lang", "langs": "--langs",
    "prompt": "--prompt", "preproc": "--preproc", "speakers": "--speakers",
    "min_speakers": "--min-speakers", "max_speakers": "--max-speakers",
    "no_diarize": None, "no_mp3": None, "overlap": None, "debug": None,
}


def _cli_args(opts: dict) -> list[str]:
    args: list[str] = []
    for k, flag in FLAGS.items():
        v = opts.get(k)
        if v is None or v is False or v == "":
            continue
        if flag is None:
            args.append("--" + k.replace("_", "-"))
        else:
            args.append(f"{flag}={v}")  # '=' form: a value starting with '-' is not taken for a flag
    return args


def call_file(out_dir: str | Path) -> Path:
    """Remote pipeline: the id of the job's running call (written by rt-transcribe-modal)."""
    return Path(out_dir).parent / "remote_call.json"


def drop_remote_call(out_dir: str | Path) -> None:
    """Cancel a remote call that no running command looks after (its data there is deleted too)."""
    f = call_file(out_dir)
    if not (settings.remote and f.exists()):
        return
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run([settings.transcribe_cmd, "--cancel", "-o", str(out_dir)], timeout=30, capture_output=True,
                       env={**os.environ, "RT_CALL_FILE": str(f)})
    f.unlink(missing_ok=True)


_edit_locks: dict[str, threading.Lock] = {}
_edit_locks_guard = threading.Lock()


def edit_lock(jid: str) -> threading.Lock:
    """Held while the transcript files of a job are rewritten, moved away or deleted."""
    with _edit_locks_guard:
        return _edit_locks.setdefault(jid, threading.Lock())


class JobStore:
    def __init__(self, db: Path):
        db.parent.mkdir(parents=True, exist_ok=True)
        self.db = db
        self.lock = threading.Lock()
        with self._conn() as c:
            c.execute("""create table if not exists jobs(
                id text primary key, status text, created real, started real, finished real,
                input text, input_name text, options text, out_dir text, error text, returncode int)""")
            cols = {r["name"] for r in c.execute("pragma table_info(jobs)")}
            if "queued_at" not in cols:  # FIFO key (a rerun re-queues at the back)
                c.execute("alter table jobs add column queued_at real")
            if "pid" not in cols:  # process group of the running pipeline
                c.execute("alter table jobs add column pid int")
            if "user" not in cols:  # owner (recordings from the extension); null = admin/local
                c.execute("alter table jobs add column user text")
            # a server restart interrupts running jobs; their pipeline (own session) may still run
            for r in c.execute("select pid from jobs where status='running' and pid is not null").fetchall():
                if _is_pipeline(r["pid"]):  # the pid may have been reused after a reboot
                    kill_stale(r["pid"])
            if settings.remote:  # the call is still running (or finished) there: first in the queue again
                for r in c.execute("select id, out_dir from jobs where status='running'").fetchall():
                    if call_file(r["out_dir"]).exists():
                        c.execute("update jobs set status='queued', started=null, pid=null where id=?", (r["id"],))
            c.execute("update jobs set status='failed', error='interrupted by server restart', finished=? "
                      "where status='running'", (time.time(),))

    @contextlib.contextmanager
    def _conn(self):
        # sqlite3's own context manager commits but never closes: close explicitly so file
        # descriptors do not pile up until GC (launchd's soft limit is 256)
        c = sqlite3.connect(self.db, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def create(self, input_path: Path, input_name: str, options: dict, job_id: str | None = None,
               user: str | None = None, terms: str | None = None) -> dict:
        jid = job_id or uuid.uuid4().hex[:12]
        out = settings.jobs_dir / jid / "out"
        out.mkdir(parents=True, exist_ok=True)
        job_terms.write_job(out.parent, terms)  # before the insert: the worker may claim the job at once
        with self.lock, self._conn() as c:
            now = time.time()
            c.execute("insert into jobs(id,status,created,queued_at,input,input_name,options,out_dir,user) "
                      "values(?,?,?,?,?,?,?,?,?)",
                      (jid, "queued", now, now, str(input_path), input_name, json.dumps(options), str(out), user))
        return self.get(jid)

    def copy_done(self, job: dict, user: str, name: str) -> str:
        """A finished job of another user's own with the same transcript files (no audio, no log)."""
        jid = uuid.uuid4().hex[:12]
        out = settings.jobs_dir / jid / "out"
        out.mkdir(parents=True, exist_ok=True)
        for f in ("transcript.txt", "transcript.md", "transcript.srt", "transcript.json"):
            if (Path(job["out_dir"]) / f).exists():
                shutil.copyfile(Path(job["out_dir"]) / f, out / f)
        with self.lock, self._conn() as c:
            # created/finished as in the original: both expire on the same day
            c.execute("insert into jobs(id,status,created,queued_at,finished,returncode,input,input_name,options,out_dir,user) "
                      "values(?,?,?,?,?,?,?,?,?,?,?)", (jid, "done", job["created"], job["created"], job["finished"], 0, "",
                                                        name, "{}", str(out), user))
        return jid

    def count(self, status: str) -> int:
        with self._conn() as c:
            return c.execute("select count(*) from jobs where status=?", (status,)).fetchone()[0]

    def get(self, jid: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("select * from jobs where id=?", (jid,)).fetchone()
        return _row(r) if r else None

    def list(self, limit: int = 50) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("select * from jobs order by created desc limit ?", (limit,)).fetchall()
        return [_row(r) for r in rows]

    def update(self, jid: str, **fields) -> None:
        if "options" in fields:
            fields["options"] = json.dumps(fields["options"])
        keys = ", ".join(f"{k}=?" for k in fields)
        with self.lock, self._conn() as c:
            c.execute(f"update jobs set {keys} where id=?", (*fields.values(), jid))

    def claim_next(self) -> dict | None:
        """Atomically move the oldest queued job to running (a cancel cannot slip in between)."""
        with self.lock, self._conn() as c:
            r = c.execute("select * from jobs where status='queued' "
                          "order by coalesce(queued_at, created) limit 1").fetchone()
            if not r:
                return None
            c.execute("update jobs set status='running', started=?, error=null, returncode=null, finished=null "
                      "where id=? and status='queued'", (time.time(), r["id"]))
        return self.get(r["id"])

    def cancel(self, jid: str) -> bool:
        """queued/running -> cancelled; False if the job was already finished."""
        with self.lock, self._conn() as c:
            n = c.execute("update jobs set status='cancelled', finished=? where id=? and status in "
                          "('queued','running')", (time.time(), jid)).rowcount
        return n > 0

    def queue_position(self, jid: str) -> int | None:
        job = self.get(jid)
        if not job or job["status"] != "queued":
            return None
        with self._conn() as c:
            return c.execute("select count(*) from jobs where status='queued' and "
                             "coalesce(queued_at, created) < ?",
                             (job.get("queued_at") or job["created"],)).fetchone()[0]

    _EXPIRED = ("status in ('done','failed','cancelled') and coalesce(finished, created) < ? "
                "and (user is not null or ?)")

    def finished_before(self, cutoff: float, local: bool = True) -> "list[str]":
        """Finished jobs (done/failed/cancelled) older than cutoff: retention candidates.
        local=False: only jobs of recordings (with a user), not those made through /jobs."""
        with self._conn() as c:
            return [r["id"] for r in c.execute(f"select id from jobs where {self._EXPIRED}", (cutoff, local))]

    def delete_expired(self, jid: str, cutoff: float, local: bool = True) -> bool:
        """Delete the record if it is still expired (a rerun may have re-queued the job)."""
        with self.lock, self._conn() as c:
            return c.execute(f"delete from jobs where id=? and {self._EXPIRED}", (jid, cutoff, local)).rowcount > 0

    def delete(self, jid: str) -> None:
        with self.lock, self._conn() as c:
            c.execute("delete from jobs where id=?", (jid,))


def _is_pipeline(pid: int) -> bool:
    cmd = command_line(pid)
    return bool(cmd) and Path(settings.transcribe_cmd).name in cmd


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["options"] = json.loads(d["options"] or "{}")
    return d


def job_view(job: dict, store: JobStore) -> dict:
    """Public job representation: status + live pipeline stage + result manifest."""
    out = Path(job["out_dir"])
    v = {k: job[k] for k in ("id", "status", "created", "started", "finished", "input_name", "options", "error")}
    if v["error"]:
        v["error"] = settings.path_map.to_client_text(v["error"])  # log tail: server paths
    st = out / "pipeline_status.json"
    if st.exists():
        try:
            v["stage"] = json.loads(st.read_text(encoding="utf-8"))
        except ValueError:
            pass
    res = out / "result.json"
    if job["status"] == "done" and res.exists():
        r = json.loads(res.read_text(encoding="utf-8"))
        v["result"] = {k: r.get(k) for k in ("mode", "edited_by", "seconds", "files", "local_edit_failed",
                                             "platform", "asr_model")}
        v["agent_edited"] = (out / "agent_edits.json").exists()
    if (n := job_terms.of_job(out.parent)) is not None:
        v["terms"] = n  # how many; the text stays private
    if job["status"] == "queued":
        v["queue_position"] = store.queue_position(job["id"])
    return v


class Worker(threading.Thread):
    def __init__(self, store: JobStore):
        super().__init__(daemon=True, name="rt-worker")
        self.store = store
        self.stop_evt = threading.Event()
        self.wake = threading.Event()
        self.idle = threading.Event()
        self.idle.set()
        self.current: tuple[str, ProcTree] | None = None
        self._claim = threading.Lock()
        self.active: str | None = None  # the claimed job, from claim to final status
        self._term_at: float | None = None

    def run(self) -> None:
        while not self.stop_evt.is_set():
            job = None
            try:
                with self._claim:  # wait_released() must not miss a job that was just claimed
                    job = self.store.claim_next()
                    self.active = job["id"] if job else None
                if not job:
                    self.wake.wait(2.0)
                    self.wake.clear()
                    continue
                self.idle.clear()
                try:
                    self._run_job(job)
                finally:
                    self.active = None
                    self.idle.set()
            except Exception as e:  # never let one bad job kill the queue
                import traceback
                traceback.print_exc()
                with contextlib.suppress(Exception):
                    if job and (self.store.get(job["id"]) or {}).get("status") == "running":
                        self.store.update(job["id"], status="failed", finished=time.time(),
                                          error=f"server error: {type(e).__name__}: {e}")
                time.sleep(1)

    def _terminate(self, t: ProcTree) -> None:
        if self._term_at is None:
            self._term_at = time.time()
        if self.stop_evt.is_set() and settings.remote:
            t.detach()
        else:
            t.terminate()

    def _wait(self, t: ProcTree) -> tuple[int, bool]:
        """Wait for the pipeline; terminate on timeout/cancel/shutdown, kill after KILL_GRACE_S."""
        deadline = time.time() + settings.job_timeout_s
        timed_out = False
        while True:
            try:
                return t.p.wait(timeout=1), timed_out
            except subprocess.TimeoutExpired:
                pass
            if self._term_at is None and (time.time() >= deadline or self.stop_evt.is_set()):
                timed_out = time.time() >= deadline
                self._terminate(t)
            elif self._term_at is not None and time.time() - self._term_at > KILL_GRACE_S:
                t.kill()

    def _run_job(self, job: dict) -> None:
        jid, out = job["id"], Path(job["out_dir"])
        if (self.store.get(jid) or {}).get("status") != "running":  # cancelled/purged right after the claim
            return
        log_path = out.parent / "pipeline.log"
        cmd = [settings.transcribe_cmd, job["input"], "-o", str(out), *_cli_args(job["options"])]
        if job_terms.job_file(out.parent).exists():  # local and Modal pipeline alike
            cmd += ["--terms", str(job_terms.job_file(out.parent))]
        out.mkdir(parents=True, exist_ok=True)
        self._term_at = None
        with open(log_path, "a", encoding="utf-8") as logf:
            logf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} run: {' '.join(cmd[:2])} ... \n")
            logf.flush()
            try:
                p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                     env={**os.environ, "RT_CALL_FILE": str(call_file(out))}, **popen_kwargs())
            except OSError as e:
                self.store.update(jid, status="failed", finished=time.time(), error=f"cannot start pipeline: {e}")
                return
            t = ProcTree(p)
            self.current = (jid, t)
            self.store.update(jid, pid=p.pid)
            if (self.store.get(jid) or {}).get("status") != "running":  # cancelled/purged while starting
                self._terminate(t)
            try:
                rc, timed_out = self._wait(t)
            finally:
                t.close()  # leftovers of the tree (ffmpeg, workers, llama-server)
                self.current = None
            if timed_out:
                logf.write(f"\n[timeout after {settings.job_timeout_s}s]\n")
        cur = self.store.get(jid)
        if cur is None:  # purged meanwhile
            return
        if cur["status"] == "cancelled":
            drop_remote_call(out)  # only if the command was killed before it could do it
            self.store.update(jid, finished=time.time(), returncode=rc, pid=None)
        elif self.stop_evt.is_set() and settings.remote and rc != 0:
            # queued_at is unchanged: the next start takes it first and picks the call up
            self.store.update(jid, status="queued", started=None, returncode=None, pid=None)
        elif self.stop_evt.is_set() and rc != 0:
            self.store.update(jid, status="failed", finished=time.time(), returncode=rc, pid=None,
                              error="interrupted by server shutdown")
        elif rc == 0 and not timed_out:
            self.store.update(jid, status="done", finished=time.time(), returncode=0, pid=None)
        else:
            try:
                tail = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
            except OSError:
                tail = []
            err = f"timeout after {settings.job_timeout_s}s" if timed_out else " | ".join(tail)
            self.store.update(jid, status="failed", finished=time.time(), returncode=rc, pid=None, error=err)

    def cancel(self, jid: str) -> bool:
        """Mark a queued/running job cancelled; signal its pipeline if it runs. True = it was running."""
        if not self.store.cancel(jid):
            return False
        cur = self.current
        if cur and cur[0] == jid:
            self._terminate(cur[1])
            return True
        job = self.store.get(jid)
        if job and self.active != jid:  # re-queued after a restart: its call may still be running
            drop_remote_call(job["out_dir"])
        return False

    def wait_released(self, jid: str, timeout: float = KILL_GRACE_S + 5) -> bool:
        """After cancel(): wait until the worker no longer runs this job (its process is gone)."""
        end = time.time() + timeout
        while time.time() < end:
            with self._claim:
                if self.active != jid:
                    return True
            time.sleep(0.2)
        return False

    def shutdown(self, timeout: float = KILL_GRACE_S + 5) -> None:
        """Server shutdown: stop taking jobs and terminate the running pipeline (no orphans)."""
        self.stop_evt.set()
        self.wake.set()
        cur = self.current
        if cur:
            self._terminate(cur[1])
        self.idle.wait(timeout)
