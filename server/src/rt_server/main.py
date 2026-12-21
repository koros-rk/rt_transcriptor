"""rt-server: start the HTTP API (+ MCP at /mcp/) with uvicorn.

  rt-server [--host 127.0.0.1] [--port 8765] [--no-mcp]
Settings: RT_HOST, RT_PORT, RT_DATA_DIR, RT_API_KEY, RT_ALLOWED_DIRS, RT_ALLOWED_HOSTS, RT_PATH_MAP,
RT_TRANSCRIBE_CMD, RT_APPLY_CMD, RT_JOB_TIMEOUT (see config.py / docs/interfaces.md).
Runs on macOS and Linux (native, or in a Linux container).
"""

from __future__ import annotations

import argparse
import logging
import re

import uvicorn

from .config import settings

# one-time secrets in paths and queries (an upload address, the login request, OAuth codes) stay
# out of the access log
_SECRET = re.compile(r"(/uploads/|[?&](?:req|code|state)=)[^&\s\"]+")


class _HideSecrets(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3 and isinstance(record.args[2], str):
            record.args = (*record.args[:2], _SECRET.sub(r"\1…", record.args[2]), *record.args[3:])
        return True


def users_cli(argv: list[str]) -> None:
    """rt-server users add NAME [--admin] | passwd NAME | disable NAME | enable NAME | list
    | hash  (prints the hash of a password, for RT_INIT_PASSWORD_HASH)"""
    import getpass

    from .users import UserStore
    ap = argparse.ArgumentParser(prog="rt-server users", description=users_cli.__doc__)
    ap.add_argument("action", choices=["add", "passwd", "disable", "enable", "list", "hash"])
    ap.add_argument("name", nargs="?")
    ap.add_argument("--admin", action="store_true")
    a = ap.parse_args(argv)
    us = UserStore(settings.users_db_path)
    if a.action == "hash":
        from .users import make_hash
        pw = getpass.getpass("password: ")
        if pw != getpass.getpass("again: "):
            raise SystemExit("passwords differ")
        try:
            print(make_hash(pw))
        except ValueError as e:
            raise SystemExit(f"rt-server users: {e}")
        return
    if a.action == "list":
        for u in us.list():
            print(f"{u['name']:24} {u['role']:6} {'disabled' if u['disabled'] else ''}")
        return
    if not a.name:
        raise SystemExit("rt-server users: NAME is required")
    try:
        if a.action in ("add", "passwd"):
            pw = getpass.getpass(f"password for {a.name}: ")
            if pw != getpass.getpass("again: "):
                raise SystemExit("passwords differ")
            if a.action == "add":
                us.add(a.name, pw, "admin" if a.admin else "user")
            else:
                us.set_password(a.name, pw)  # also logs the user out everywhere
        else:
            us.set_disabled(a.name, a.action == "disable")
    except ValueError as e:
        raise SystemExit(f"rt-server users: {e}")
    print("ok")


def init_user() -> None:
    """RT_INIT_USER + RT_INIT_PASSWORD_HASH: the first user of a hosted server, where nobody can type
    a password into a terminal. An existing user is left alone (a later password change stays)."""
    import os

    from .users import UserStore
    name, pw_hash = os.environ.get("RT_INIT_USER"), os.environ.get("RT_INIT_PASSWORD_HASH")
    if not (name and pw_hash):
        return
    us = UserStore(settings.users_db_path)
    if any(u["name"] == name for u in us.list()):
        return
    try:
        us.add(name, "", pw_hash=pw_hash.strip())
    except ValueError as e:
        raise SystemExit(f"rt-server: RT_INIT_USER: {e}")
    print(f"rt-server: user {name} created")


def main() -> None:
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "users":
        return users_cli(sys.argv[2:])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=settings.host)
    ap.add_argument("--port", type=int, default=settings.port)
    ap.add_argument("--no-mcp", action="store_true", help="do not mount /mcp/ (people's agents, with RT_PUBLIC_URL)")
    a = ap.parse_args()
    settings.host, settings.port = a.host, a.port
    if a.host not in ("127.0.0.1", "localhost", "::1") and not settings.api_key:
        raise SystemExit(
            f"rt-server: refusing to listen on {a.host} without RT_API_KEY (the API would be open "
            "to the network).\n"
            "  * Either set RT_API_KEY (clients send Authorization: Bearer <key>),\n"
            "  * or keep the server on 127.0.0.1 and forward the port. In a container: run rt-server on "
            "127.0.0.1:8765 inside it,\n    forward with `socat TCP-LISTEN:8766,fork,reuseaddr TCP:127.0.0.1:8765`, "
            "and publish only on the host loopback\n    (compose: ports: [\"127.0.0.1:8765:8766\"]). "
            "No key is needed then and nothing is exposed to the LAN.")
    init_user()
    from .api import create_app
    logging.getLogger("uvicorn.access").addFilter(_HideSecrets())
    uvicorn.run(create_app(mount_mcp=not a.no_mcp), host=a.host, port=a.port, log_level="info")


if __name__ == "__main__":
    main()
