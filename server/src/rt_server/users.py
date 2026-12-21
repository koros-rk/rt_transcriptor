"""Users, password login and sessions for the public part of the API (recorder extension,
Telegram bot, web front). Design: docs/design/recorder-extension.md, 4.1 and 4.4.

- passwords: scrypt (per-user salt); never stored or logged in clear text;
- login -> access token (30 min) + refresh token (30 days, single use, rotated on refresh);
  only SHA-256 hashes of tokens are stored; reusing a spent refresh token revokes every
  session of that user (token theft), except within REUSE_GRACE seconds: a client whose answer
  got lost, or two requests that refresh at once, get another pair of the same session family;
- failed logins are counted in SQLite (they survive a restart): 5 per user name in 15 min lock the
  name for 15 min (doubling on repeat up to LOCK_MAX), 20 per client IP in 15 min give HTTP 429.
  Unknown names are counted and locked the same way, so the answers do not tell which names exist.
  An attempt is booked before the password is checked: parallel requests cannot exceed the limit.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .terms import MAX_LISTS as MAX_TERMS_LISTS, count as count_terms

ACCESS_TTL = 30 * 60
REFRESH_TTL = 30 * 24 * 3600
WINDOW = 15 * 60
USER_FAILS = 5
IP_FAILS = 20
LOCK_BASE = 15 * 60
LOCK_MAX = 4 * 3600      # anyone can lock a known name by failing on purpose: keep that bounded
LOCK_MEMORY = 24 * 3600  # a quiet day resets the doubling
REUSE_GRACE = 60.0       # s; see refresh()
MIN_PASSWORD, MAX_PASSWORD = 12, 256
SCRYPT = (2 ** 15, 8, 3)  # n, r, p (OWASP); stored with the hash, so they can be raised later
SCRYPT_V0 = (2 ** 14, 8, 1)  # hashes without parameters: "scrypt$salt$hash"
_hashing = threading.BoundedSemaphore(4)  # each check takes 32 MB and ~0.2 s of CPU
DEFAULT_SETTINGS = {"mode": "headless", "langs": "uk,ru,en", "notify_expiry": True,
                    "terms": None}  # name of the user's terms list for new recordings (None: no terms)
EMAIL = re.compile(r"[a-z0-9._+-]{1,64}@(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24}")
PASSWORD_CHARS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/l/I
REJECTED_S = 24 * 3600


def norm_email(s: str) -> str | None:
    """The login form of an email address (lower case), or None."""
    s = s.strip().lower()
    return s if len(s) <= 64 and EMAIL.fullmatch(s) else None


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


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32, maxmem=128 * 1024 * 1024).hex()


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = SCRYPT
    return f"scrypt${n}${r}${p}${salt.hex()}${_scrypt(password, salt, n, r, p)}"


def _check_password(password: str, stored: str) -> bool:
    try:
        _, *params, salt, dk = stored.split("$")
        n, r, p = map(int, params) if params else SCRYPT_V0
        got = _scrypt(password, bytes.fromhex(salt), n, r, p)
    except ValueError:
        return False
    return hmac.compare_digest(got, dk)


def _ip_key(ip: str) -> str:
    """One IPv6 customer has a whole /64: count it as one address."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip[:64]
    if a.version == 6 and a.ipv4_mapped:
        return str(a.ipv4_mapped)
    return str(ipaddress.ip_network((a, 64), strict=False)) if a.version == 6 else str(a)


_DUMMY = _hash_password("x" * MIN_PASSWORD)  # same work for unknown users (no user enumeration by timing)


HASH = re.compile(r"scrypt\$\d+\$\d+\$\d+\$[0-9a-f]{32}\$[0-9a-f]{64}")


def make_hash(password: str) -> str:
    UserStore._password_ok(password)
    return _hash_password(password)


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
            create table if not exists login_locks(user text primary key, until real, n int);
            create table if not exists signups(tg_id int primary key, email text, tg_name text, at real, rejected real);
            create table if not exists terms(user text, name text, body text, updated real, primary key(user, name));
            create table if not exists oauth_clients(id text primary key, name text, info text, created real, ip text);
            create table if not exists oauth_pending(hash text primary key, client text, params text, exp real);
            create table if not exists oauth_codes(hash text primary key, client text, user text, data text, exp real);
            """)
            cols = {r["name"] for r in c.execute("pragma table_info(users)")}
            if "tg_id" not in cols:  # the person's Telegram account (the bot)
                c.execute("alter table users add column tg_id int")
                c.execute("alter table users add column tg_name text")
            c.execute("create unique index if not exists users_tg on users(tg_id)")
            cols = {r["name"] for r in c.execute("pragma table_info(sessions)")}
            if "kind" not in cols:  # "app" (extension, bot, front) or "mcp" (an agent, OAuth: oauth.py)
                c.execute("alter table sessions add column kind text not null default 'app'")
                c.execute("alter table sessions add column client text")  # OAuth client id
                c.execute("alter table sessions add column used real")  # last request, at most per minute
            if "family" not in {r["name"] for r in c.execute("pragma table_info(oauth_codes)")}:
                c.execute("alter table oauth_codes add column family text")  # set once the code was used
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

    @contextlib.contextmanager
    def _tx(self):
        """Write transaction that holds SQLite's write lock from its first read: check-then-write
        is atomic also against the `rt-server users` CLI, which is another process."""
        with self.lock, self._conn() as c:
            c.execute("begin immediate")
            yield c

    # ---- users (admin CLI) -------------------------------------------------------------
    def add(self, name: str, password: str, role: str = "user", pw_hash: str | None = None) -> None:
        if not name or len(name) > 64 or not all(ch.isalnum() or ch in "._-+@" for ch in name):
            raise ValueError("user name: 1-64 letters, digits or . _ - + @")
        if name == "admin" and role != "admin":
            raise ValueError("the name admin is the local administrator: add it with --admin")
        if pw_hash is None:
            self._password_ok(password)
        elif not HASH.fullmatch(pw_hash):
            raise ValueError("not a password hash (make one with `rt-server users hash`)")
        with self.lock, self._conn() as c:
            if c.execute("select 1 from users where name=?", (name,)).fetchone():
                raise ValueError(f"user {name} exists")
            c.execute("insert into users(name,pw,role,created,settings) values(?,?,?,?,?)",
                      (name, pw_hash or _hash_password(password), role, time.time(), json.dumps(DEFAULT_SETTINGS)))

    @staticmethod
    def _password_ok(password: str) -> None:
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"password must be at least {MIN_PASSWORD} characters")
        if len(password) > MAX_PASSWORD:  # /auth/login refuses longer ones
            raise ValueError(f"password must be at most {MAX_PASSWORD} characters")

    @staticmethod
    def _unlock(c, name: str) -> None:
        c.execute("delete from login_locks where user=?", (name,))
        c.execute("update login_events set ok=-1 where user=? and ok=0", (name,))

    def set_password(self, name: str, password: str) -> None:
        self._password_ok(password)
        with self.lock, self._conn() as c:
            if not c.execute("update users set pw=? where name=?", (_hash_password(password), name)).rowcount:
                raise ValueError(f"no user {name}")
            c.execute("update sessions set revoked=1 where user=?", (name,))
            c.execute("delete from spent_refresh where user=?", (name,))
            self._unlock(c, name)

    def set_disabled(self, name: str, disabled: bool) -> None:
        with self.lock, self._conn() as c:
            if not c.execute("update users set disabled=? where name=?", (int(disabled), name)).rowcount:
                raise ValueError(f"no user {name}")
            if disabled:
                c.execute("update sessions set revoked=1 where user=?", (name,))
            else:
                self._unlock(c, name)

    def list(self) -> list[dict]:
        with self._conn() as c:
            return [{"name": r["name"], "role": r["role"], "disabled": bool(r["disabled"]),
                     "created": r["created"]} for r in c.execute("select * from users order by name")]

    def get_settings(self, name: str) -> dict:
        with self._conn() as c:
            r = c.execute("select settings from users where name=?", (name,)).fetchone()
        return {**DEFAULT_SETTINGS, **json.loads((r and r["settings"]) or "{}")}

    def update_settings(self, name: str, changes: dict) -> dict:
        with self._tx() as c:
            r = c.execute("select settings from users where name=?", (name,)).fetchone()
            s = {**DEFAULT_SETTINGS, **json.loads((r and r["settings"]) or "{}"), **changes}
            c.execute("update users set settings=? where name=?", (json.dumps(s), name))
        return s

    # ---- terms lists (terms.py): private to their user -----------------------------------
    def terms_lists(self, user: str) -> "list[dict]":
        default = self.get_settings(user).get("terms")
        with self._conn() as c:
            rows = c.execute("select name, body, updated from terms where user=? order by name", (user,)).fetchall()
        return [{"name": r["name"], "terms": count_terms(r["body"]), "bytes": len(r["body"].encode()),
                 "updated": r["updated"], "default": r["name"] == default} for r in rows]

    def terms_get(self, user: str, name: str) -> str | None:
        with self._conn() as c:
            r = c.execute("select body from terms where user=? and name=?", (user, name)).fetchone()
        return r["body"] if r else None

    def terms_put(self, user: str, name: str, body: str) -> bool:
        """Create or replace a list. -> True if it is new. ValueError past MAX_LISTS."""
        with self._tx() as c:
            new = not c.execute("select 1 from terms where user=? and name=?", (user, name)).fetchone()
            if new and c.execute("select count(*) from terms where user=?", (user,)).fetchone()[0] >= MAX_TERMS_LISTS:
                raise ValueError(f"at most {MAX_TERMS_LISTS} terms lists")
            c.execute("insert or replace into terms(user, name, body, updated) values(?,?,?,?)",
                      (user, name, body, time.time()))
        return new

    def terms_delete(self, user: str, name: str) -> bool:
        with self._tx() as c:
            gone = c.execute("delete from terms where user=? and name=?", (user, name)).rowcount > 0
            r = c.execute("select settings from users where name=?", (user,)).fetchone()
            s = json.loads((r and r["settings"]) or "{}")
            if gone and s.get("terms") == name:  # no default that points nowhere
                s["terms"] = None
                c.execute("update users set settings=? where name=?", (json.dumps(s), user))
        return gone

    # ---- people of the Telegram bot --------------------------------------------------------
    def by_telegram(self, tg: int) -> dict | None:
        with self._conn() as c:
            r = c.execute("select name, role, disabled from users where tg_id=?", (tg,)).fetchone()
        return dict(r) if r else None

    def telegram_of(self, name: str | None) -> int | None:
        with self._conn() as c:
            r = c.execute("select tg_id from users where name=? and disabled=0", (name,)).fetchone()
        return r["tg_id"] if r else None

    def signup_of(self, tg: int) -> dict | None:
        with self._conn() as c:
            r = c.execute("select * from signups where tg_id=?", (tg,)).fetchone()
        if r is None or (r["rejected"] and r["rejected"] < time.time() - REJECTED_S):
            return None
        return {"email": r["email"], "state": "rejected" if r["rejected"] else "pending"}

    def request_signup(self, tg: int, email: str, tg_name: str) -> bool:
        """Ask for an account; True = a new request (the owner must be told)."""
        now = time.time()
        with self._tx() as c:
            if c.execute("select 1 from users where tg_id=?", (tg,)).fetchone():
                raise AuthError(409, "has_account")
            # one answer for "taken" and "asked for by somebody else"
            if c.execute("select 1 from users where name=? and tg_id is not null", (email,)).fetchone() or \
                    c.execute("select 1 from signups where email=? and tg_id!=? and rejected is null", (email, tg)).fetchone():
                raise AuthError(409, "email_taken")
            old = c.execute("select * from signups where tg_id=?", (tg,)).fetchone()
            if old and old["rejected"] and old["rejected"] > now - REJECTED_S:
                raise AuthError(403, "rejected")
            if c.execute("select count(*) from signups where rejected is null").fetchone()[0] >= 100 and not old:
                raise AuthError(429, "too_many")
            c.execute("insert or replace into signups values(?,?,?,?,null)", (tg, email, tg_name, now))
            return old is None or bool(old["rejected"]) or old["email"] != email

    def approve(self, tg: int) -> str:
        pw = _hash_password(secrets.token_urlsafe(32))  # nobody knows it: the bot asks for a new one
        with self._tx() as c:
            s = c.execute("select * from signups where tg_id=? and rejected is null", (tg,)).fetchone()
            if s is None:
                raise AuthError(404, "not_found")
            if not c.execute("update users set tg_id=?, tg_name=? where name=? and tg_id is null",
                             (tg, s["tg_name"], s["email"])).rowcount:  # e.g. made with `users add` before the bot
                c.execute("insert into users(name,pw,role,created,settings,tg_id,tg_name) values(?,?,?,?,?,?,?)",
                          (s["email"], pw, "user", time.time(), json.dumps(DEFAULT_SETTINGS), tg, s["tg_name"]))
            c.execute("delete from signups where tg_id=?", (tg,))
        return s["email"]

    def reject(self, tg: int) -> str:
        with self._tx() as c:
            s = c.execute("select * from signups where tg_id=? and rejected is null", (tg,)).fetchone()
            if s is None:
                raise AuthError(404, "not_found")
            c.execute("update signups set rejected=? where tg_id=?", (time.time(), tg))
        return s["email"]

    def signups(self) -> "list[dict]":
        with self._conn() as c:
            return [{"tg": r["tg_id"], "email": r["email"], "name": r["tg_name"], "at": r["at"]}
                    for r in c.execute("select * from signups where rejected is null order by at")]

    def people(self) -> "list[dict]":
        with self._conn() as c:
            return [{"name": r["name"], "tg_name": r["tg_name"], "tg": r["tg_id"], "disabled": bool(r["disabled"])}
                    for r in c.execute("select * from users order by created")]

    def new_password(self, name: str) -> str:
        pw = "".join(secrets.choice(PASSWORD_CHARS) for _ in range(20))
        self.set_password(name, pw)
        return pw

    def delete(self, name: str) -> None:
        with self._tx() as c:
            for q in ("delete from sessions where user=?", "delete from spent_refresh where user=?",
                      "delete from login_locks where user=?", "delete from login_events where user=?",
                      "delete from terms where user=?", "delete from users where name=?"):
                c.execute(q, (name,))

    # ---- login and sessions ------------------------------------------------------------
    def login(self, name: str, password: str, ip: str, issue: bool = True) -> dict:
        """Check the password (with the lockouts) and open a session; issue=False only checks it
        (the OAuth login page: the session comes with the token exchange) -> {"user": name}."""
        # login_events.ok: 1 = success, 0 = wrong (or still being checked), -1 = refused unchecked
        now, ip = time.time(), _ip_key(ip)
        blocked = AuthError(429, "too many failed logins, try later")
        refused, u, event = False, None, None
        with self._tx() as c:
            c.execute("delete from login_events where at<?", (now - 30 * 24 * 3600,))
            if c.execute("select count(*) from login_events where ip=? and ok<=0 and at>?",
                         (ip, now - WINDOW)).fetchone()[0] >= IP_FAILS:
                refused = True
            else:
                refused = self._locked(c, name, now) or self._fails(c, name, now) >= USER_FAILS
                event = c.execute("insert into login_events values(?,?,?,?)",
                                  (now, name, ip, -1 if refused else 0)).lastrowid
                u = c.execute("select * from users where name=?", (name,)).fetchone()
        if refused:
            raise blocked
        if not _hashing.acquire(timeout=10):
            with self._tx() as c:
                c.execute("delete from login_events where rowid=?", (event,))
            raise AuthError(503, "busy, try again")
        try:
            good = _check_password(password, u["pw"] if u else _DUMMY) and u is not None
        finally:
            _hashing.release()
        with self._tx() as c:
            if good:  # the password may have been changed or the user disabled while we hashed
                cur = c.execute("select pw, disabled from users where name=?", (name,)).fetchone()
                good = cur is not None and cur["pw"] == u["pw"] and not cur["disabled"]
            if good:
                c.execute("update login_events set ok=1 where rowid=?", (event,))
                c.execute("delete from login_locks where user=?", (name,))
                return self._new_session(c, name, family=secrets.token_hex(8)) if issue else {"user": name}
            if self._fails(c, name, now) >= USER_FAILS and not self._locked(c, name, now):
                k = c.execute("select * from login_locks where user=?", (name,)).fetchone()
                n = k["n"] + 1 if k and k["until"] > now - LOCK_MEMORY else 1
                c.execute("insert or replace into login_locks values(?,?,?)",
                          (name, now + min(LOCK_MAX, LOCK_BASE * 2 ** min(n - 1, 10)), n))
        raise AuthError(401, "wrong user or password")

    @staticmethod
    def _locked(c, name: str, now: float) -> bool:
        return c.execute("select 1 from login_locks where user=? and until>?", (name, now)).fetchone() is not None

    @staticmethod
    def _fails(c, name: str, now: float) -> int:
        """Wrong passwords in the window; those that led to an earlier lock do not count again."""
        k = c.execute("select until from login_locks where user=?", (name,)).fetchone()
        return c.execute("select count(*) from login_events where user=? and ok=0 and at>?",
                         (name, max(now - WINDOW, k["until"] if k else 0))).fetchone()[0]

    @staticmethod
    def _new_session(c, user: str, family: str, kind: str = "app", client: str | None = None,
                     created: float | None = None) -> dict:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        c.execute("insert into sessions(id,user,access_hash,access_exp,refresh_hash,refresh_exp,created,family,"
                  "kind,client,used) values(?,?,?,?,?,?,?,?,?,?,?)",
                  (secrets.token_hex(8), user, _h(access), now + ACCESS_TTL, _h(refresh), now + REFRESH_TTL,
                   created or now, family, kind, client, now))
        return {"access_token": access, "refresh_token": refresh, "token_type": "bearer",
                "expires_in": ACCESS_TTL, "user": user}

    def refresh(self, refresh_token: str, kind: str = "app", client: str | None = None) -> dict:
        """A new pair for a refresh token of this kind (and, for "mcp", this OAuth client): an
        agent's token does not work in /auth/refresh, nor another agent's in OAuth."""
        h, now = _h(refresh_token), time.time()
        # decide inside the transaction, raise after it: an exception inside `with` would roll
        # back the revocation below
        with self._tx() as c:
            s = c.execute("select * from sessions where refresh_hash=?", (h,)).fetchone()
            if s is None:
                spent = c.execute("select * from spent_refresh where hash=?", (h,)).fetchone()
                live = spent and c.execute("select kind, client, created from sessions where family=? "
                                           "order by created limit 1", (spent["family"],)).fetchone()
                if spent and live and (live["kind"], live["client"]) != (kind, client):
                    spent = None  # not this caller's: as unknown, and revokes nothing
                if spent and now - spent["at"] < REUSE_GRACE and self._family_alive(c, spent, now):
                    return self._new_session(c, spent["user"], spent["family"], kind, client, live["created"])
                if spent and kind == "mcp":
                    # an agent's: several processes of one agent share its saved token, so an old one
                    # is likelier than a theft. End that agent's login only, not the person's others
                    c.execute("update sessions set revoked=1 where family=?", (spent["family"],))
                    c.execute("delete from spent_refresh where family=?", (spent["family"],))
                elif spent:  # a used refresh token came back: assume it was stolen
                    c.execute("update sessions set revoked=1 where user=?", (spent["user"],))
                    c.execute("delete from spent_refresh where user=?", (spent["user"],))
                error = "invalid refresh token"
            elif (s["kind"], s["client"]) != (kind, client):
                error = "invalid refresh token"
            elif s["refresh_exp"] < now or not self._family_alive(c, s, now):
                error = "session expired, log in again"
            else:
                c.execute("insert or replace into spent_refresh values(?,?,?,?)",
                          (h, s["family"], s["user"], now))
                c.execute("delete from sessions where id=?", (s["id"],))
                return self._new_session(c, s["user"], s["family"], kind, client, s["created"])
        raise AuthError(401, error)

    @staticmethod
    def _family_alive(c, s, now: float) -> bool:
        """The login this token belongs to still has a valid session and the user is enabled."""
        return c.execute("select 1 from sessions s join users u on u.name=s.user where s.family=? and "
                         "s.revoked=0 and s.refresh_exp>=? and u.disabled=0",
                         (s["family"], now)).fetchone() is not None

    def authenticate(self, access_token: str, kind: str = "app") -> Principal | None:
        """The user of a live access token of this kind ("app": extension/bot/front, "mcp": an agent)."""
        now = time.time()
        with self._conn() as c:
            r = c.execute("select s.id, s.user, s.access_exp, s.revoked, s.kind, s.used, u.role, u.disabled "
                          "from sessions s join users u on u.name=s.user where s.access_hash=?",
                          (_h(access_token),)).fetchone()
            if r is None or r["revoked"] or r["disabled"] or r["access_exp"] < now or r["kind"] != kind:
                return None
            if kind == "mcp" and (r["used"] or 0) < now - 60:  # "last used" of a connected agent
                c.execute("update sessions set used=? where id=?", (now, r["id"]))
        return Principal(r["user"], r["role"])

    # ---- connected agents (MCP sessions, oauth.py) ---------------------------------------
    def agents(self, user: str) -> "list[dict]":
        """The person's connected agents: one per login (session family), newest first."""
        now = time.time()
        with self._conn() as c:
            rows = c.execute(
                "select s.family, s.client, min(s.created) as created, max(s.used) as used, o.name as cname "
                "from sessions s left join oauth_clients o on o.id=s.client "
                "where s.user=? and s.kind='mcp' and s.revoked=0 and s.refresh_exp>=? "
                "group by s.family order by created desc", (user, now)).fetchall()
        return [{"id": r["family"], "client": r["cname"] or "MCP client", "connected": r["created"],
                 "used": r["used"]} for r in rows]

    def disconnect_agent(self, user: str, family: str | None = None) -> int:
        """Revoke one connected agent (or all of them) -> how many logins were revoked."""
        with self.lock, self._conn() as c:
            q, args = "user=? and kind='mcp' and revoked=0", [user]
            if family is not None:
                q, args = q + " and family=?", args + [family]
            n = len({r[0] for r in c.execute(f"select family from sessions where {q}", args)})
            c.execute(f"update sessions set revoked=1 where {q}", args)
        return n

    def revoke_family_of(self, token: str, client: str | None = None) -> None:
        """OAuth revocation: the login (session family) of an access or refresh token ends; with
        `client`, only if the token was issued to that client."""
        h = _h(token)
        with self.lock, self._conn() as c:
            r = c.execute("select family from sessions where (access_hash=? or refresh_hash=?) and kind='mcp'"
                          + (" and client=?" if client else ""), (h, h, client) if client else (h, h)).fetchone()
            if r:
                c.execute("update sessions set revoked=1 where family=?", (r["family"],))

    def logout(self, access_token: str, everywhere: bool = False) -> None:
        with self.lock, self._conn() as c:
            r = c.execute("select user, family from sessions where access_hash=?",
                          (_h(access_token),)).fetchone()
            if r is None:
                return
            if everywhere:
                c.execute("update sessions set revoked=1 where user=?", (r["user"],))
            else:
                c.execute("update sessions set revoked=1 where family=?", (r["family"],))

    def prune(self) -> None:
        now = time.time()
        with self.lock, self._conn() as c:
            c.execute("delete from sessions where refresh_exp<? or revoked=1", (now,))
            c.execute("delete from spent_refresh where at<?", (now - REFRESH_TTL,))
            c.execute("delete from login_locks where until<?", (now - LOCK_MEMORY,))
            c.execute("delete from oauth_pending where exp<?", (now,))
            c.execute("delete from oauth_codes where exp<?", (now,))
            # registered agents that never logged in (dynamic registration is open to anybody)
            c.execute("delete from oauth_clients where created<? and id not in (select client from sessions "
                      "where client is not null)", (now - 24 * 3600,))
