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
            c.execute("create table if not exists meta(key text primary key, value text)")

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
            c.execute("insert into recordings(id,user,platform,meeting_id,status,created,client,options,warnings) "
                      "values(?,?,?,?,?,?,?,?,?)", (rid, user, platform, (meeting_id or "")[:64] or None,
                                                    "receiving", time.time(), client_json,
                                                    json.dumps(options), "[]"))
        (self.dir(rid) / "chunks").mkdir(parents=True, exist_ok=True)
        return self.get(rid)

    def get(self, rid: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("select * from recordings where id=?", (rid,)).fetchone()
        return _row(r) if r else None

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
                      "notified=null, duration=null, finish_at=null, warnings='[]', last_chunk=? where id=?",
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
