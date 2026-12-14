"""Webhooks for the Telegram bot / web front (design: recorder-extension.md, 5.3).

RT_NOTIFY_URL receives a JSON POST per event; with RT_NOTIFY_SECRET every request carries
  X-RT-Timestamp: <unix seconds>
  X-RT-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<body>">
so the receiver can check origin and freshness. Bodies hold ids, user, platform, duration and
status only, never transcript text. Delivery: background thread, 3 attempts (0, 10, 60 s).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import sys
import threading
import time
import urllib.request

EVENTS = ("recording_started", "recording_ready", "transcript_ready", "edit_failed", "failed", "silent_recording")
DELAYS = (0, 10, 60)


def sign(secret: str, ts: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


class Notifier(threading.Thread):
    def __init__(self, url: str | None = None, secret: str | None = None):
        super().__init__(daemon=True, name="rt-notify")
        self.url = url if url is not None else os.environ.get("RT_NOTIFY_URL") or None
        self.secret = secret if secret is not None else os.environ.get("RT_NOTIFY_SECRET") or None
        self.q: queue.Queue = queue.Queue(maxsize=1000)  # a dead receiver must not eat the memory
        self.sent: list[dict] = []  # last deliveries (tests, debugging)

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def emit(self, event: str, **data) -> None:
        if not self.enabled:
            return
        try:
            self.q.put_nowait({"event": event, "at": round(time.time(), 3), **data})
        except queue.Full:
            print(f"rt-server: webhook queue is full, {event} dropped", file=sys.stderr, flush=True)
            return
        if not self.is_alive():
            try:
                self.start()
            except RuntimeError:
                pass

    def run(self) -> None:
        while True:
            msg = self.q.get()
            for delay in DELAYS:
                if delay:
                    time.sleep(delay)
                if self._post(msg):
                    break

    def _post(self, msg: dict) -> bool:
        body = json.dumps(msg, ensure_ascii=False).encode()
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "User-Agent": "rt-transcriptor"}
        if self.secret:
            headers |= {"X-RT-Timestamp": ts, "X-RT-Signature": sign(self.secret, ts, body)}
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url, data=body, headers=headers), timeout=10) as r:
                ok = 200 <= r.status < 300
        except Exception:
            ok = False
        self.sent.append({**msg, "ok": ok})
        del self.sent[:-50]
        return ok


def recording_payload(rec: dict, **extra) -> dict:
    return {"recording_id": rec["id"], "user": rec["user"], "platform": rec["platform"],
            "duration": rec.get("duration"), "job_id": rec.get("job_id"), **extra}
