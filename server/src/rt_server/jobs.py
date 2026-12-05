"""Job store (SQLite) and a single worker that runs the pipeline CLI per job.

One job at a time: the pipeline uses the whole GPU / unified memory. Each job runs in its
own process (`rt-transcribe`), so a crash or OOM never takes the server down.

Job folder: <data>/jobs/<id>/  input/<file> (uploads)  out/ (pipeline output)  pipeline.log
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .config import settings

STATUSES = ("queued", "running", "done", "failed", "cancelled")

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
            args += [flag, str(v)]
    return args


class JobStore:
    def __init__(self, db: Path):
        db.parent.mkdir(parents=True, exist_ok=True)
        self.db = db
        self.lock = threading.Lock()
        with self._conn() as c:
            c.execute("""create table if not exists jobs(
                id text primary key, status text, created real, started real, finished real,
                input text, input_name text, options text, out_dir text, error text, returncode int)""")
            # a server restart interrupts running jobs
            c.execute("update jobs set status='failed', error='interrupted by server restart', finished=? "
                      "where status='running'", (time.time(),))

    def _conn(self):
        c = sqlite3.connect(self.db, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def create(self, input_path: Path, input_name: str, options: dict, job_id: str | None = None) -> dict:
        jid = job_id or uuid.uuid4().hex[:12]
        out = settings.jobs_dir / jid / "out"
        out.mkdir(parents=True, exist_ok=True)
        with self.lock, self._conn() as c:
            c.execute("insert into jobs(id,status,created,input,input_name,options,out_dir) values(?,?,?,?,?,?,?)",
                      (jid, "queued", time.time(), str(input_path), input_name, json.dumps(options), str(out)))
        return self.get(jid)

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

    def next_queued(self) -> dict | None:
        with self._conn() as c:
            r = c.execute("select * from jobs where status='queued' order by created limit 1").fetchone()
        return _row(r) if r else None

    def queue_position(self, jid: str) -> int | None:
        job = self.get(jid)
        if not job or job["status"] != "queued":
            return None
        with self._conn() as c:
            return c.execute("select count(*) from jobs where status='queued' and created < ?",
                             (job["created"],)).fetchone()[0]

    def delete(self, jid: str) -> None:
        with self.lock, self._conn() as c:
            c.execute("delete from jobs where id=?", (jid,))


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["options"] = json.loads(d["options"] or "{}")
    return d


def job_view(job: dict, store: JobStore) -> dict:
    """Public job representation: status + live pipeline stage + result manifest."""
    out = Path(job["out_dir"])
    v = {k: job[k] for k in ("id", "status", "created", "started", "finished", "input_name", "options", "error")}
    st = out / "pipeline_status.json"
    if st.exists():
        try:
            v["stage"] = json.loads(st.read_text())
        except ValueError:
            pass
    res = out / "result.json"
    if job["status"] == "done" and res.exists():
        r = json.loads(res.read_text())
        v["result"] = {k: r.get(k) for k in ("mode", "edited_by", "seconds", "files", "local_edit_failed",
                                             "platform", "asr_model")}
        v["agent_edited"] = (out / "agent_edits.json").exists()
    if job["status"] == "queued":
        v["queue_position"] = store.queue_position(job["id"])
    return v


class Worker(threading.Thread):
    def __init__(self, store: JobStore):
        super().__init__(daemon=True, name="rt-worker")
        self.store = store
        self.stop_evt = threading.Event()
        self.wake = threading.Event()
        self.current: tuple[str, subprocess.Popen] | None = None

    def run(self) -> None:
        while not self.stop_evt.is_set():
            job = self.store.next_queued()
            if not job:
                self.wake.wait(2.0)
                self.wake.clear()
                continue
            self._run_job(job)

    def _run_job(self, job: dict) -> None:
        jid, out = job["id"], Path(job["out_dir"])
        log_path = out.parent / "pipeline.log"
        cmd = [settings.transcribe_cmd, job["input"], "-o", str(out), *_cli_args(job["options"])]
        self.store.update(jid, status="running", started=time.time(), error=None, returncode=None, finished=None)
        with open(log_path, "a", encoding="utf-8") as logf:
            logf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} run: {' '.join(cmd[:2])} ... \n")
            logf.flush()
            p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
            self.current = (jid, p)
            try:
                rc = p.wait(timeout=settings.job_timeout_s)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGTERM)
                rc = p.wait()
                logf.write(f"\n[timeout after {settings.job_timeout_s}s]\n")
            finally:
                self.current = None
        cur = self.store.get(jid)
        if cur and cur["status"] == "cancelled":
            self.store.update(jid, finished=time.time(), returncode=rc)
            return
        if rc == 0:
            self.store.update(jid, status="done", finished=time.time(), returncode=0)
        else:
            tail = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
            self.store.update(jid, status="failed", finished=time.time(), returncode=rc, error=" | ".join(tail))

    def cancel(self, jid: str) -> bool:
        cur = self.current
        self.store.update(jid, status="cancelled", finished=time.time())
        if cur and cur[0] == jid:
            try:
                os.killpg(cur[1].pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            return True
        return False
