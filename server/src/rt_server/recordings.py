"""Recordings streamed by the browser extension: chunk intake, assembly, hand-off to the queue.
Design: docs/design/recorder-extension.md, sections 3 and 4.2.

Folder: <data>/recordings/<id>/chunks/<seq>.webm -> recording.webm (assembled, remuxed)
Status: receiving -> assembling -> queued -> (the job's status) ; failed ; the transcript and
everything else come from the job (`job_id`). `deleting` = being removed, invisible to clients;
the housekeeper completes a deletion that was interrupted.

The uploaded bytes are untrusted: ffmpeg gets them only as Matroska/WebM from a local file.
"""

from __future__ import annotations

import contextlib
import errno
import json
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

MAX_CHUNK = 2 * 1024 * 1024        # bytes per PUT (10 s of Opus at 48 kbit/s is ~60 KB)
MAX_SEQ = 4000                      # 2 h are 720 full 10-s packets; a packet may be shorter
MAX_BYTES = 400 * 1024 * 1024       # per recording
MAX_OPEN = 3                        # recordings in "receiving" per user
MISSING_WAIT = 10 * 60              # after finish: wait this long for late packets
STALE_RECEIVING = 6 * 3600          # no packet for this long: finish what arrived
IDLE_RECEIVING = 10 * 60            # no packet for this long: does not count towards MAX_OPEN
MAX_CLIENT = 2000                   # characters of the `client` JSON
MAX_DURATION = 2 * 3600             # s (owner decision); the extension stops there itself, anything
                                    # beyond it is cut. Small files can claim to be any length
CUT_SLACK = 60                      # s tolerated over MAX_DURATION before cutting
ABANDONED = "not_finished_by_client"  # assembled without a finish: late packets reopen it
MIN_FREE = 2 * 1024 ** 3            # bytes that must stay free on the data disk
EBML = b"\x1a\x45\xdf\xa3"          # first bytes of every WebM file
PLATFORMS = ("meet", "zoom", "other")


class RecError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


class RecordingStore:
    def __init__(self, db: Path, root: Path):
        self.db, self.root = db, root
        self.lock = threading.Lock()
        with self._conn() as c:
            c.execute("""create table if not exists recordings(
                id text primary key, user text not null, platform text, meeting_id text, status text,
                created real, last_chunk real, finish_at real, chunks_expected int, chunks int default 0,
                bytes int default 0, job_id text, error text, client text, options text, warnings text,
                duration real, finished real)""")
            cols = {r["name"] for r in c.execute("pragma table_info(recordings)")}
            if "notified" not in cols:  # last job state a webhook was sent for
                c.execute("alter table recordings add column notified text")
            if "end_reason" not in cols:  # why the client stopped: user, call_end, limit, tab_closed
                c.execute("alter table recordings add column end_reason text")
            for col, kind in (("title", "text"), ("origin", "text default 'extension'"),  # extension, upload, shared
                              ("shared_by", "text"), ("source", "text"),  # copy: who sent it, of which recording
                              ("bot_msg", "int"), ("expiry_told", "int"),
                              # transcript editor: null (not edited), pending, running, done, failed
                              ("edit_status", "text"), ("edit_error", "text"), ("edit_info", "text")):
                if col not in cols:
                    c.execute(f"alter table recordings add column {col} {kind}")
            if "code" not in cols:  # the short code people and agents name a recording by (CODE_CHARS)
                c.execute("alter table recordings add column code text")
            c.execute("create unique index if not exists recordings_code on recordings(code)")
            for (rid,) in c.execute("select id from recordings where code is null").fetchall():
                c.execute("update recordings set code=? where id=?", (_new_code(c), rid))  # older recordings
            c.execute("create table if not exists meta(key text primary key, value text)")
            # shares wait here until the transcript exists; then the person gets a copy of their own
            c.execute("create table if not exists shares(rid text, email text, by_user text, at real, done int default 0, "
                      "primary key(rid, email))")
            c.execute("create table if not exists events(id integer primary key autoincrement, due real, event text, "
                      "user text, data text)")
            c.execute("create table if not exists usage(user text, month text, seconds real, primary key(user, month))")
            c.execute("create table if not exists editor_spend(month text primary key, usd real)")
        self.events_on = False  # set when there is a bot to read them
        self.editing = False    # set when a model edits the transcripts (RT_EDITORS)

    @contextlib.contextmanager
    def _conn(self):
        c = sqlite3.connect(self.db, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def dir(self, rid: str) -> Path:
        return self.root / rid

    def create(self, user: str, platform: str, meeting_id: str | None, client: dict, options: dict) -> dict:
        if platform not in PLATFORMS:
            raise RecError(422, f"platform must be one of {', '.join(PLATFORMS)}")
        client_json = json.dumps(client)
        if len(client_json) > MAX_CLIENT:  # refuse, never cut: half a JSON text is unreadable
            raise RecError(422, f"client: at most {MAX_CLIENT} characters of JSON")
        self.root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.root).free < MIN_FREE:
            raise RecError(507, "the server is out of disk space")
        with self.lock, self._conn() as c:
            # a crashed browser never finishes its recording: idle ones must not block new ones
            n = c.execute("select count(*) from recordings where user=? and status='receiving' and "
                          "coalesce(last_chunk, created)>?", (user, time.time() - IDLE_RECEIVING)).fetchone()[0]
            if n >= MAX_OPEN:
                raise RecError(429, f"at most {MAX_OPEN} recordings in progress per user")
            rid = secrets.token_hex(16)  # 128 bits: ids are not guessable
            c.execute("insert into recordings(id,user,platform,meeting_id,status,created,client,options,warnings,code) "
                      "values(?,?,?,?,?,?,?,?,?,?)", (rid, user, platform, (meeting_id or "")[:64] or None,
                                                      "receiving", time.time(), client_json,
                                                      json.dumps(options), "[]", _new_code(c)))
        (self.dir(rid) / "chunks").mkdir(parents=True, exist_ok=True)
        return self.get(rid)

    def create_upload(self, user: str, title: str | None) -> dict:
        self.root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.root).free < MIN_FREE:
            raise RecError(507, "the server is out of disk space")
        rid = secrets.token_hex(16)
        with self.lock, self._conn() as c:
            c.execute("insert into recordings(id,user,platform,status,created,client,options,warnings,origin,title,code) "
                      "values(?,?,?,?,?,?,?,?,?,?,?)", (rid, user, "other", "uploading", time.time(), "{}", "{}", "[]",
                                                        "upload", title, _new_code(c)))
        self.dir(rid).mkdir(parents=True, exist_ok=True)
        return self.get(rid)

    def create_copy(self, rec: dict, email: str, by: str, job_id: str) -> str | None:
        """The recipient's own recording of a finished transcript; None = they have one already."""
        rid, source = secrets.token_hex(16), rec["source"] or rec["id"]
        with self.lock, self._conn() as c:
            if c.execute("select 1 from recordings where user=? and (source=? or id=?) and status!='deleting'",
                         (email, source, source)).fetchone():
                return None
            c.execute("insert into recordings(id,user,platform,status,created,client,options,warnings,origin,title,"
                      "shared_by,source,job_id,duration,notified,code) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (rid, email, rec["platform"], "queued", rec["created"], "{}", "{}", "[]", "shared", rec["title"],
                       by, source, job_id, rec["duration"], "done", _new_code(c)))
        return rid

    # ---- lists for the bot (the jobs table is in the same database) ------------------------
    _ACTIVE = ("(r.status in ('receiving','assembling','uploading') or (r.status='queued' and "
               "(j.status in ('queued','running') or r.edit_status in ('pending','running'))))")

    def page(self, user: str, what: str, offset: int, limit: int) -> "tuple[list[dict], int]":
        where = "r.user=? and r.status!='deleting'" + {"active": f" and {self._ACTIVE}", "shared": " and r.origin='shared'"}.get(what, "")
        q = f"from recordings r left join jobs j on j.id=r.job_id where {where}"
        with self._conn() as c:
            rows = c.execute(f"select r.* {q} order by r.created desc, r.id limit ? offset ?", (user, limit, offset)).fetchall()
            return [_row(r) for r in rows], c.execute(f"select count(*) {q}", (user,)).fetchone()[0]

    def counts(self, user: str) -> dict:
        return {k: self.page(user, k, 0, 1)[1] for k in ("all", "active", "shared")}

    def unfinished_uploads(self, user: str) -> int:
        with self._conn() as c:
            return c.execute(f"select count(*) from recordings r left join jobs j on j.id=r.job_id where r.user=? and "
                             f"r.origin='upload' and {self._ACTIVE}", (user,)).fetchone()[0]

    def user_stats(self) -> dict:
        month = time.strftime("%Y-%m")
        with self._conn() as c:
            n = {r[0]: r[1] for r in c.execute("select user, count(*) from recordings where status!='deleting' group by user")}
            h = {r[0]: r[1] for r in c.execute("select user, seconds from usage where month=?", (month,))}
        return {u: {"recordings": n.get(u, 0), "hours": round(h.get(u, 0) / 3600, 1)} for u in {*n, *h}}

    @staticmethod
    def ended(rec: dict, job: dict | None) -> float | None:
        """When the retention period of this recording started (None = not finished)."""
        if job and job["status"] in ("done", "failed", "cancelled"):
            return job["finished"] or job["created"]
        return (rec["finished"] or rec["created"]) if rec["status"] == "failed" else None

    # ---- transcript editor -----------------------------------------------------------------
    def state(self, rec: dict, job: dict | None) -> str:
        """What people see. The transcript may be given out only if this is "done": with editing on,
        a finished recognition is raw text that nobody should get."""
        if not job:
            return rec["status"]
        if job["status"] != "done":
            return {"running": "transcribing"}.get(job["status"], job["status"])
        # `notified`: transcripts announced before editing was switched on, and shared copies
        st = rec["edit_status"] or ("pending" if self.editing and rec["notified"] != "done" else None)
        return {"pending": "editing", "running": "editing", "failed": "edit_failed"}.get(st, "done")

    def next_edit(self) -> dict | None:
        with self._conn() as c:
            r = c.execute("select r.* from recordings r join jobs j on j.id=r.job_id where r.status='queued' and "
                          "r.edit_status in ('pending','running') and j.status='done' order by r.created limit 1").fetchone()
        return _row(r) if r else None

    def edit_is(self, rec: dict, status: str) -> bool:
        with self._conn() as c:
            return c.execute("select 1 from recordings where id=? and job_id=? and status='queued' and edit_status=?",
                             (rec["id"], rec["job_id"], status)).fetchone() is not None

    def edit_move(self, rec: dict, old: "tuple[str | None, ...]", new: str | None, **f) -> bool:
        """Change edit_status if it is one of `old` and the recording still has the same job."""
        f = {"edit_status": new, **f}
        with self.lock, self._conn() as c:
            return c.execute(f"update recordings set {', '.join(k + '=?' for k in f)} where id=? and job_id=? and "
                             f"status='queued' and coalesce(edit_status,'') in ({','.join('?' * len(old))})",
                             (*f.values(), rec["id"], rec["job_id"], *(o or "" for o in old))).rowcount > 0

    def edit_retry(self, rec: dict) -> None:
        """Only the edit again: the recognition is there and paid for. Without an editor (switched
        off since the failure) the transcript goes out as it is."""
        self.edit_move(rec, ("failed",), "pending" if self.editing else None, edit_error=None, notified=None)

    def edits_waiting(self) -> int:
        with self._conn() as c:
            return c.execute("select count(*) from recordings where status='queued' and "
                             "edit_status in ('pending','running')").fetchone()[0]

    def edit_reset(self, job_id: str) -> None:
        """The job is recognised again: its new text has to be edited (and announced) anew."""
        with self.lock, self._conn() as c:
            c.execute("update recordings set edit_status=null, edit_error=null, edit_info=null"
                      + (", notified=null" if self.editing else "") + " where job_id=?", (job_id,))

    def set_notified(self, rec: dict, value: str) -> None:
        """Nothing happens if the recording moved on since `rec` was read."""
        with self.lock, self._conn() as c:
            c.execute("update recordings set notified=? where id=? and job_id is ? and edit_status is ?",
                      (value, rec["id"], rec["job_id"], rec["edit_status"]))

    def add_editor_spend(self, usd: float) -> None:
        if usd:
            with self.lock, self._conn() as c:
                c.execute("insert into editor_spend values(?,?) on conflict(month) do update set usd=usd+excluded.usd",
                          (time.strftime("%Y-%m"), usd))

    def editor_spend(self) -> float:
        with self._conn() as c:
            r = c.execute("select usd from editor_spend where month=?", (time.strftime("%Y-%m"),)).fetchone()
        return r[0] if r else 0.0

    # ---- monthly use: kept apart, so deleting a recording does not give the hours back -----
    def add_usage(self, user: str, seconds: float | None) -> None:
        with self.lock, self._conn() as c:
            c.execute("insert into usage values(?,?,?) on conflict(user, month) do update set seconds=seconds+excluded.seconds",
                      (user, time.strftime("%Y-%m"), seconds or 0.0))

    def used_seconds(self, user: str) -> float:
        with self._conn() as c:
            r = c.execute("select seconds from usage where user=? and month=?", (user, time.strftime("%Y-%m"))).fetchone()
        return r[0] if r else 0.0

    # ---- sharing ---------------------------------------------------------------------------
    def add_share(self, rid: str, email: str, by: str) -> None:
        with self.lock, self._conn() as c:
            c.execute("insert or replace into shares values(?,?,?,?,0)", (rid, email, by, time.time()))

    def open_shares(self, rid: str) -> "list[dict]":
        with self._conn() as c:
            return [dict(r) for r in c.execute("select * from shares where rid=? and done=0", (rid,))]

    def share_done(self, rid: str, email: str) -> None:
        with self.lock, self._conn() as c:
            c.execute("update shares set done=1 where rid=? and email=?", (rid, email))

    def share_count(self, user: str) -> int:
        with self._conn() as c:
            return c.execute("select count(*) from shares where by_user=? and at>?", (user, time.time() - 86400)).fetchone()[0]

    # ---- events for the bot: stored until it confirms them -----------------------------------
    def emit(self, event: str, user: str | None = None, due: float | None = None, **data) -> None:
        if self.events_on:
            with self.lock, self._conn() as c:
                c.execute("insert into events(due,event,user,data) values(?,?,?,?)",
                          (due or time.time(), event, user, json.dumps(data, ensure_ascii=False)))

    def due_events(self, limit: int = 50) -> "list[dict]":
        with self._conn() as c:
            return [{"id": r["id"], "event": r["event"], "user": r["user"], "data": json.loads(r["data"])}
                    for r in c.execute("select * from events where due<=? order by id limit ?", (time.time(), limit))]

    def ack_events(self, ids: "list[int]") -> None:
        with self.lock, self._conn() as c:
            c.executemany("delete from events where id=?", [(i,) for i in ids])

    def forget_user(self, user: str) -> None:
        with self.lock, self._conn() as c:
            c.execute("delete from shares where by_user=?", (user,))
            c.execute("delete from events where user=?", (user,))

    def prune_events(self, older_than: float) -> None:
        with self.lock, self._conn() as c:
            c.execute("delete from events where due<?", (older_than,))
            c.execute("delete from shares where at<?", (older_than - 30 * 86400,))

    def get(self, rid: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("select * from recordings where id=?", (rid,)).fetchone()
        return _row(r) if r else None

    def by_code(self, code: str, user: str) -> dict:
        """The user's recording with this short code ("K7Q2MX", "#k7q2mx" and "k7q2-mx" alike)."""
        code = norm_code(code)
        with self._conn() as c:
            r = c.execute("select * from recordings where code=? and user=? and status!='deleting'",
                          (code, user)).fetchone() if code else None
        if r is None:
            raise RecError(404, "recording not found")  # same answer for "not yours": no probing
        return _row(r)

    def owned(self, rid: str, user: str, admin: bool = False) -> dict:
        rec = self.get(rid)
        if not rec or rec["status"] == "deleting" or (rec["user"] != user and not admin):
            raise RecError(404, "recording not found")  # same answer for "not yours": no probing
        return rec

    def list(self, user: str | None, limit: int = 100) -> list[dict]:
        with self._conn() as c:
            q = "select * from recordings where status!='deleting'" + (" and user=?" if user else "") + \
                " order by created desc limit ?"
            return [_row(r) for r in c.execute(q, ((user, limit) if user else (limit,)))]

    def with_status(self, *statuses: str) -> "list[dict]":
        """All recordings in these states, oldest first (housekeeping)."""
        with self._conn() as c:
            return [_row(r) for r in c.execute(
                f"select * from recordings where status in ({','.join('?' * len(statuses))}) order by created",
                statuses)]

    def transition(self, rid: str, old: str, new: str, **f) -> bool:
        """Change the status only if it is still `old`; False = somebody else was faster."""
        if "warnings" in f:
            f["warnings"] = json.dumps(f["warnings"])
        f = {"status": new, **f}
        with self.lock, self._conn() as c:
            return c.execute(f"update recordings set {', '.join(k + '=?' for k in f)} where id=? and status=?",
                             (*f.values(), rid, old)).rowcount > 0

    def reopen(self, rid: str) -> "str | None | bool":
        """A recording assembled without the client's finish takes packets again (the laptop was
        offline for longer than STALE_RECEIVING). Returns the job made from the incomplete audio
        (None = there was none), or False if this recording cannot be reopened."""
        with self.lock, self._conn() as c:
            r = c.execute("select * from recordings where id=?", (rid,)).fetchone()
            if r is None or r["status"] not in ("queued", "failed"):
                return False
            warnings = json.loads(r["warnings"] or "[]")
            if ABANDONED not in warnings or not (self.dir(rid) / "chunks").is_dir():
                return False
            c.execute("update recordings set status='receiving', job_id=null, error=null, finished=null, "
                      "notified=null, edit_status=null, edit_error=null, edit_info=null, duration=null, finish_at=null, warnings='[]', last_chunk=? where id=?",
                      (time.time(), rid))
            return r["job_id"]

    def mark_deleting(self, rid: str) -> dict | None:
        """Hide the recording and stop intake; returns its final record (with job_id)."""
        with self.lock, self._conn() as c:
            c.execute("update recordings set status='deleting' where id=?", (rid,))
            r = c.execute("select * from recordings where id=?", (rid,)).fetchone()
        return _row(r) if r else None

    def meta(self, key: str) -> str | None:
        with self._conn() as c:
            r = c.execute("select value from meta where key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value: str | None) -> None:
        with self.lock, self._conn() as c:
            if value is None:
                c.execute("delete from meta where key=?", (key,))
            else:
                c.execute("insert or replace into meta values(?,?)", (key, value))

    def update(self, rid: str, **f) -> None:
        if "warnings" in f:
            f["warnings"] = json.dumps(f["warnings"])
        with self.lock, self._conn() as c:
            c.execute(f"update recordings set {', '.join(k + '=?' for k in f)} where id=?", (*f.values(), rid))

    def put_chunk(self, rec: dict, seq: int, data: bytes) -> None:
        if not 0 <= seq < MAX_SEQ:
            raise RecError(422, "bad chunk number")
        if not data:
            raise RecError(422, "empty chunk")
        if len(data) > MAX_CHUNK:
            raise RecError(413, "chunk too large")
        p = self.dir(rec["id"]) / "chunks" / f"{seq:05d}.webm"
        with self.lock:
            # the record may have changed since the caller read it (parallel packets, assembly, delete)
            rec = self.get(rec["id"])
            if rec is None or rec["status"] == "deleting":
                raise RecError(404, "recording not found")
            if rec["status"] not in ("receiving", "assembling"):
                raise RecError(409, f"recording is {rec['status']}")
            old = p.stat().st_size if p.exists() else 0  # a repeated seq replaces (idempotent retry)
            if (rec["bytes"] or 0) - old + len(data) > MAX_BYTES:
                raise RecError(413, "recording too large")
            tmp = p.with_suffix(".part")
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(data)
                tmp.replace(p)
            except OSError as e:  # 5xx: the client keeps the packet and retries
                tmp.unlink(missing_ok=True)
                raise RecError(507 if e.errno == errno.ENOSPC else 500, "cannot store the packet")
            with self._conn() as c:
                c.execute("update recordings set bytes=bytes-?+?, chunks=chunks+?, last_chunk=? where id=?",
                          (old, len(data), 0 if old else 1, time.time(), rec["id"]))

    def present(self, rid: str) -> list[int]:
        return sorted(int(p.stem) for p in (self.dir(rid) / "chunks").glob("*.webm"))

    def delete(self, rid: str) -> None:
        shutil.rmtree(self.dir(rid), ignore_errors=True)
        with self.lock, self._conn() as c:
            c.execute("delete from recordings where id=?", (rid,))
            c.execute("delete from shares where rid=? and done=0", (rid,))


CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L: read aloud and typed by hand
CODE_LEN = 6  # 31^6 ≈ 900 million


def _new_code(c) -> str:
    """A short code no recording has (inside the caller's transaction)."""
    while True:
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(CODE_LEN))
        if not c.execute("select 1 from recordings where code=?", (code,)).fetchone():
            return code


def norm_code(code: str) -> str | None:
    s = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    return s if len(s) == CODE_LEN and all(ch in CODE_CHARS for ch in s) else None


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ("client", "options", "warnings"):
        d[k] = json.loads(d[k] or ("[]" if k == "warnings" else "{}"))
    return d


def assemble(chunks_dir: Path, out: Path, expected: int | None) -> dict:
    """Concatenate the packets in order (MediaRecorder writes one continuous WebM stream, so the
    bytes join cleanly) and remux with ffmpeg so the file gets a duration and cues.
    Returns {"duration": s, "gaps": [missing seq...], "cut": True if it was longer than allowed}."""
    seqs = sorted(int(p.stem) for p in chunks_dir.glob("*.webm"))
    if not seqs:
        raise RecError(422, "no audio received")
    last = max(seqs[-1], (expected or 0) - 1)
    gaps = [i for i in range(last + 1) if i not in set(seqs)]
    if 0 in gaps:
        raise RecError(422, "the first packet (WebM header) is missing")
    with open(chunks_dir / "00000.webm", "rb") as f:
        if f.read(4) != EBML:
            raise RecError(422, "not a WebM recording")
    raw, part = out.with_name("raw.webm"), out.with_name("part.webm")
    with open(raw, "wb") as f:
        for s in seqs:
            f.write((chunks_dir / f"{s:05d}.webm").read_bytes())
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RecError(500, "ffmpeg not found on the server")
    # the format is forced: by content ffmpeg would also accept playlists (HLS, concat), which
    # can name other files and URLs
    src = ["-protocol_whitelist", "file", "-f", "matroska", "-i", str(raw)]
    dst = ["-map", "0:a:0", "-t", str(MAX_DURATION + CUT_SLACK)]
    try:
        r = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-fflags", "+genpts+discardcorrupt", *src, *dst,
                            "-c:a", "copy", str(part)], capture_output=True, text=True, errors="replace", timeout=600)
        if r.returncode != 0:  # a damaged stream: re-encode what is readable
            r = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-err_detect", "ignore_err", *src, *dst,
                                "-c:a", "libopus", "-b:a", "48k", str(part)],
                               capture_output=True, text=True, errors="replace", timeout=1800)
            if r.returncode != 0:
                # details (server paths) go to the server log only
                print(f"rt-server: {raw}: {r.stderr.strip()[-500:]}", file=sys.stderr, flush=True)
                raise RecError(422, "cannot read the received audio")
        duration = probe_duration(part)
        part.replace(out)  # GET .../audio never sees a half-written file
    finally:
        raw.unlink(missing_ok=True)
        part.unlink(missing_ok=True)
    return {"duration": duration, "gaps": gaps, "cut": bool(duration and duration >= MAX_DURATION + CUT_SLACK - 1)}


# containers people send; playlists (hls, concat, dash) are not here: they can name other files and URLs
MEDIA = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,ogg,wav,w64,aiff,flac,aac,asf,avi,amr,mpeg,mpegts,caf,opus"


def extract_audio(src: Path, out: Path, max_seconds: float) -> float:
    """The first audio track of a file somebody sent, without re-encoding if the container allows it.
    RecError codes: bad_file, no_audio, too_long."""
    safe = ["-protocol_whitelist", "file", "-format_whitelist", MEDIA]
    try:
        r = subprocess.run(["ffprobe", "-v", "error", *safe, "-select_streams", "a:0", "-show_entries",
                            "stream=codec_name:format=duration", "-of", "json", str(src)], capture_output=True, text=True,
                           errors="replace", timeout=60)
        if r.returncode != 0:
            raise RecError(422, "bad_file")
        if not json.loads(r.stdout or "{}").get("streams"):
            raise RecError(422, "no_audio")
        for codec in (["copy"], ["flac"]):  # flac: a codec Matroska has no name for (AMR)
            r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *safe, "-i", str(src), "-map", "0:a:0", "-vn",
                                "-t", str(max_seconds + 60), "-c:a", *codec, str(out)], capture_output=True, text=True,
                               errors="replace", timeout=600)
            if r.returncode == 0:
                break
        else:
            raise RecError(422, "bad_file")
    except subprocess.TimeoutExpired:
        raise RecError(422, "bad_file") from None
    seconds = probe_duration(out)
    if not seconds:
        raise RecError(422, "bad_file")
    if seconds > max_seconds:
        raise RecError(422, "too_long")
    return seconds


def probe_duration(p: Path) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True, timeout=60)
    try:
        return round(float(r.stdout.strip()), 2)
    except ValueError:
        return None


def max_volume(p: Path) -> float | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    r = subprocess.run([ffmpeg, "-nostdin", "-nostats", "-i", str(p), "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=600)
    for line in r.stderr.splitlines():
        if "max_volume:" in line:
            with contextlib.suppress(ValueError):
                return float(line.split("max_volume:")[1].split("dB")[0])
    return None
