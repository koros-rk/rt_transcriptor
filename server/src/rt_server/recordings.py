"""Recordings streamed by the browser extension: chunk intake, assembly, hand-off to the queue.
Design: docs/design/recorder-extension.md, sections 3 and 4.2.

Folder: <data>/recordings/<id>/chunks/<seq>.webm -> recording.webm (assembled, remuxed)
Status: receiving -> assembling -> queued -> (the job's status) ; failed ; the transcript and
everything else come from the job (`job_id`).
"""

from __future__ import annotations

import contextlib
import json
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

MAX_CHUNK = 2 * 1024 * 1024        # bytes per PUT (10 s of Opus at 48 kbit/s is ~60 KB)
MAX_SEQ = 4000                      # > 8 h of 10-s packets
MAX_BYTES = 400 * 1024 * 1024       # per recording
MAX_OPEN = 3                        # recordings in "receiving" per user
MISSING_WAIT = 10 * 60              # after finish: wait this long for late packets
STALE_RECEIVING = 6 * 3600          # no packet for this long: finish what arrived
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
        with self.lock, self._conn() as c:
            n = c.execute("select count(*) from recordings where user=? and status='receiving'", (user,)).fetchone()[0]
            if n >= MAX_OPEN:
                raise RecError(429, f"at most {MAX_OPEN} recordings in progress per user")
            rid = secrets.token_hex(16)  # 128 bits: ids are not guessable
            c.execute("insert into recordings(id,user,platform,meeting_id,status,created,client,options,warnings) "
                      "values(?,?,?,?,?,?,?,?,?)", (rid, user, platform, (meeting_id or "")[:64] or None,
                                                    "receiving", time.time(), json.dumps(client)[:2000],
                                                    json.dumps(options), "[]"))
        (self.dir(rid) / "chunks").mkdir(parents=True, exist_ok=True)
        return self.get(rid)

    def get(self, rid: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("select * from recordings where id=?", (rid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        for k in ("client", "options", "warnings"):
            d[k] = json.loads(d[k] or ("[]" if k == "warnings" else "{}"))
        return d

    def owned(self, rid: str, user: str, admin: bool = False) -> dict:
        rec = self.get(rid)
        if not rec or (rec["user"] != user and not admin):
            raise RecError(404, "recording not found")  # same answer for "not yours": no probing
        return rec

    def list(self, user: str | None, limit: int = 100) -> list[dict]:
        with self._conn() as c:
            q = "select id from recordings" + (" where user=?" if user else "") + " order by created desc limit ?"
            ids = [r["id"] for r in c.execute(q, ((user, limit) if user else (limit,)))]
        return [self.get(i) for i in ids]

    def update(self, rid: str, **f) -> None:
        if "warnings" in f:
            f["warnings"] = json.dumps(f["warnings"])
        with self.lock, self._conn() as c:
            c.execute(f"update recordings set {', '.join(k + '=?' for k in f)} where id=?", (*f.values(), rid))

    def put_chunk(self, rec: dict, seq: int, data: bytes) -> None:
        if rec["status"] not in ("receiving", "assembling"):
            raise RecError(409, f"recording is {rec['status']}")
        if not 0 <= seq < MAX_SEQ:
            raise RecError(422, "bad chunk number")
        if not data:
            raise RecError(422, "empty chunk")
        if len(data) > MAX_CHUNK:
            raise RecError(413, "chunk too large")
        p = self.dir(rec["id"]) / "chunks" / f"{seq:05d}.webm"
        with self.lock:
            old = p.stat().st_size if p.exists() else 0  # a repeated seq replaces (idempotent retry)
            if (rec["bytes"] or 0) - old + len(data) > MAX_BYTES:
                raise RecError(413, "recording too large")
            tmp = p.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(p)
            with self._conn() as c:
                c.execute("update recordings set bytes=bytes-?+?, chunks=chunks+?, last_chunk=? where id=?",
                          (old, len(data), 0 if old else 1, time.time(), rec["id"]))

    def present(self, rid: str) -> list[int]:
        return sorted(int(p.stem) for p in (self.dir(rid) / "chunks").glob("*.webm"))

    def delete(self, rid: str) -> None:
        shutil.rmtree(self.dir(rid), ignore_errors=True)
        with self.lock, self._conn() as c:
            c.execute("delete from recordings where id=?", (rid,))


def assemble(chunks_dir: Path, out: Path, expected: int | None) -> dict:
    """Concatenate the packets in order (MediaRecorder writes one continuous WebM stream, so the
    bytes join cleanly) and remux with ffmpeg so the file gets a duration and cues.
    Returns {"duration": s, "gaps": [missing seq...]}."""
    seqs = sorted(int(p.stem) for p in chunks_dir.glob("*.webm"))
    if not seqs:
        raise RecError(422, "no audio received")
    last = max(seqs[-1], (expected or 0) - 1)
    gaps = [i for i in range(last + 1) if i not in set(seqs)]
    if 0 in gaps:
        raise RecError(422, "the first packet (WebM header) is missing")
    raw = out.with_name("raw.webm")
    with open(raw, "wb") as f:
        for s in seqs:
            f.write((chunks_dir / f"{s:05d}.webm").read_bytes())
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RecError(500, "ffmpeg not found on the server")
    r = subprocess.run([ffmpeg, "-v", "error", "-y", "-fflags", "+genpts+discardcorrupt", "-i", str(raw),
                        "-vn", "-c:a", "copy", str(out)], capture_output=True, text=True, timeout=600)
    if r.returncode != 0:  # a damaged stream: re-encode what is readable
        r = subprocess.run([ffmpeg, "-v", "error", "-y", "-err_detect", "ignore_err", "-i", str(raw),
                            "-vn", "-c:a", "libopus", "-b:a", "48k", str(out)],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise RecError(422, "cannot read the received audio: " + r.stderr.strip()[-300:])
    raw.unlink(missing_ok=True)
    return {"duration": probe_duration(out), "gaps": gaps}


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
    r = subprocess.run([ffmpeg, "-nostats", "-i", str(p), "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=600)
    for line in r.stderr.splitlines():
        if "max_volume:" in line:
            with contextlib.suppress(ValueError):
                return float(line.split("max_volume:")[1].split("dB")[0])
    return None
