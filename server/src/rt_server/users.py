"""Users, password login and sessions for the public part of the API (recorder extension,
Telegram bot, web front). Design: docs/design/recorder-extension.md, 4.1 and 4.4.

- passwords: scrypt (per-user salt); never stored or logged in clear text;
- login -> access token (30 min) + refresh token (30 days, single use, rotated on refresh);
  only SHA-256 hashes of tokens are stored; reusing a spent refresh token revokes every
  session of that user (token theft);
- failed logins are counted in SQLite (they survive a restart): 5 per user in 15 min lock the
  user for 15 min (doubling on repeat), 20 per client IP in 15 min give HTTP 429.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

ACCESS_TTL = 30 * 60
REFRESH_TTL = 30 * 24 * 3600
WINDOW = 15 * 60
USER_FAILS = 5
IP_FAILS = 20
LOCK_BASE = 15 * 60
MIN_PASSWORD = 12
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}
DEFAULT_SETTINGS = {"mode": "headless", "langs": "uk,ru,en"}


class AuthError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


@dataclass
class Principal:
    user: str
    role: str  # "user" | "admin"

    @property
    def admin(self) -> bool:
        return self.role == "admin"


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, maxmem=64 * 1024 * 1024, **SCRYPT)
    return f"scrypt${salt.hex()}${dk.hex()}"


def _check_password(password: str, stored: str) -> bool:
    try:
        _, salt, dk = stored.split("$")
        got = _hash_password(password, bytes.fromhex(salt)).split("$")[2]
    except ValueError:
        return False
    return hmac.compare_digest(got, dk)


_DUMMY = _hash_password("x" * MIN_PASSWORD)  # same work for unknown users (no user enumeration by timing)


class UserStore:
    def __init__(self, db: Path):
        db.parent.mkdir(parents=True, exist_ok=True)
        self.db = db
        self.lock = threading.Lock()
        with self._conn() as c:
            c.executescript("""
            create table if not exists users(
                name text primary key, pw text not null, role text not null default 'user',
                disabled int not null default 0, created real, settings text,
                locked_until real default 0, lock_count int default 0);
            create table if not exists sessions(
                id text primary key, user text not null, access_hash text unique, access_exp real,
                refresh_hash text unique, refresh_exp real, created real, revoked int default 0,
                family text);
            create table if not exists spent_refresh(hash text primary key, family text, user text, at real);
            create table if not exists login_events(at real, user text, ip text, ok int);
            create index if not exists login_events_at on login_events(at);
            """)
        with contextlib.suppress(OSError):
            os.chmod(db, 0o600)  # password hashes and token hashes

    @contextlib.contextmanager
    def _conn(self):
        c = sqlite3.connect(self.db, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    # ---- users (admin CLI) -------------------------------------------------------------
    def add(self, name: str, password: str, role: str = "user") -> None:
        if not name or len(name) > 64 or not all(ch.isalnum() or ch in "._-@" for ch in name):
            raise ValueError("user name: 1-64 letters, digits or . _ - @")
        self._password_ok(password)
        with self.lock, self._conn() as c:
            if c.execute("select 1 from users where name=?", (name,)).fetchone():
                raise ValueError(f"user {name} exists")
            c.execute("insert into users(name,pw,role,created,settings) values(?,?,?,?,?)",
                      (name, _hash_password(password), role, time.time(), json.dumps(DEFAULT_SETTINGS)))

    @staticmethod
    def _password_ok(password: str) -> None:
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"password must be at least {MIN_PASSWORD} characters")

    def set_password(self, name: str, password: str) -> None:
        self._password_ok(password)
        with self.lock, self._conn() as c:
            if not c.execute("update users set pw=? where name=?", (_hash_password(password), name)).rowcount:
                raise ValueError(f"no user {name}")
            c.execute("update sessions set revoked=1 where user=?", (name,))

    def set_disabled(self, name: str, disabled: bool) -> None:
        with self.lock, self._conn() as c:
            if not c.execute("update users set disabled=? where name=?", (int(disabled), name)).rowcount:
                raise ValueError(f"no user {name}")
            if disabled:
                c.execute("update sessions set revoked=1 where user=?", (name,))

    def list(self) -> list[dict]:
        with self._conn() as c:
            return [{"name": r["name"], "role": r["role"], "disabled": bool(r["disabled"]),
                     "created": r["created"]} for r in c.execute("select * from users order by name")]

    def get_settings(self, name: str) -> dict:
        with self._conn() as c:
            r = c.execute("select settings from users where name=?", (name,)).fetchone()
        return {**DEFAULT_SETTINGS, **json.loads((r and r["settings"]) or "{}")}

    def update_settings(self, name: str, changes: dict) -> dict:
        s = {**self.get_settings(name), **changes}
        with self.lock, self._conn() as c:
            c.execute("update users set settings=? where name=?", (json.dumps(s), name))
        return s

    # ---- login and sessions ------------------------------------------------------------
    def login(self, name: str, password: str, ip: str) -> dict:
        now = time.time()
        with self._conn() as c:
            ip_fails = c.execute("select count(*) from login_events where ip=? and ok=0 and at>?",
                                 (ip, now - WINDOW)).fetchone()[0]
            if ip_fails >= IP_FAILS:
                raise AuthError(429, "too many failed logins from this address, try later")
            u = c.execute("select * from users where name=?", (name,)).fetchone()
        if u is None:
            _check_password(password, _DUMMY)
            self._event(name, ip, False)
            raise AuthError(401, "wrong user or password")
        if (u["locked_until"] or 0) > now:
            self._event(name, ip, False)
            raise AuthError(429, "too many failed logins for this user, try later")
        if not _check_password(password, u["pw"]) or u["disabled"]:
            self._event(name, ip, False)
            self._maybe_lock(name, now)
            raise AuthError(401, "wrong user or password")
        self._event(name, ip, True)
        with self.lock, self._conn() as c:
            c.execute("update users set lock_count=0 where name=?", (name,))
        return self._new_session(name, family=secrets.token_hex(8))

    def _event(self, user: str, ip: str, ok: bool) -> None:
        with self.lock, self._conn() as c:
            c.execute("insert into login_events values(?,?,?,?)", (time.time(), user[:64], ip, int(ok)))
            c.execute("delete from login_events where at<?", (time.time() - 30 * 24 * 3600,))

    def _maybe_lock(self, name: str, now: float) -> None:
        with self.lock, self._conn() as c:
            fails = c.execute("select count(*) from login_events where user=? and ok=0 and at>?",
                              (name, now - WINDOW)).fetchone()[0]
            if fails >= USER_FAILS:
                u = c.execute("select lock_count from users where name=?", (name,)).fetchone()
                n = (u["lock_count"] or 0) + 1
                c.execute("update users set locked_until=?, lock_count=? where name=?",
                          (now + LOCK_BASE * 2 ** (n - 1), n, name))

    def _new_session(self, user: str, family: str) -> dict:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        with self.lock, self._conn() as c:
            c.execute("insert into sessions(id,user,access_hash,access_exp,refresh_hash,refresh_exp,created,family) "
                      "values(?,?,?,?,?,?,?,?)", (secrets.token_hex(8), user, _h(access), now + ACCESS_TTL,
                                                 _h(refresh), now + REFRESH_TTL, now, family))
        return {"access_token": access, "refresh_token": refresh, "token_type": "bearer",
                "expires_in": ACCESS_TTL, "user": user}

    def refresh(self, refresh_token: str) -> dict:
        h, now = _h(refresh_token), time.time()
        # decide inside the transaction, raise after it: an exception inside `with` would roll
        # back the revocation below
        error = None
        with self.lock, self._conn() as c:
            s = c.execute("select * from sessions where refresh_hash=?", (h,)).fetchone()
            if s is None:
                spent = c.execute("select * from spent_refresh where hash=?", (h,)).fetchone()
                if spent:  # a used refresh token came back: assume it was stolen
                    c.execute("update sessions set revoked=1 where user=?", (spent["user"],))
                error = "invalid refresh token"
            else:
                u = c.execute("select disabled from users where name=?", (s["user"],)).fetchone()
                if s["revoked"] or s["refresh_exp"] < now or u is None or u["disabled"]:
                    error = "session expired, log in again"
                else:
                    c.execute("insert or replace into spent_refresh values(?,?,?,?)",
                              (h, s["family"], s["user"], now))
                    c.execute("delete from sessions where id=?", (s["id"],))
        if error:
            raise AuthError(401, error)
        return self._new_session(s["user"], s["family"])

    def authenticate(self, access_token: str) -> Principal | None:
        with self._conn() as c:
            r = c.execute("select s.user, s.access_exp, s.revoked, u.role, u.disabled from sessions s "
                          "join users u on u.name=s.user where s.access_hash=?", (_h(access_token),)).fetchone()
        if r is None or r["revoked"] or r["disabled"] or r["access_exp"] < time.time():
            return None
        return Principal(r["user"], r["role"])

    def logout(self, access_token: str, everywhere: bool = False) -> None:
        with self.lock, self._conn() as c:
            r = c.execute("select user from sessions where access_hash=?", (_h(access_token),)).fetchone()
            if r is None:
                return
            if everywhere:
                c.execute("update sessions set revoked=1 where user=?", (r["user"],))
            else:
                c.execute("update sessions set revoked=1 where access_hash=?", (_h(access_token),))

    def prune(self) -> None:
        now = time.time()
        with self.lock, self._conn() as c:
            c.execute("delete from sessions where refresh_exp<? or revoked=1", (now,))
            c.execute("delete from spent_refresh where at<?", (now - REFRESH_TTL,))
