"""rt-server: start the HTTP API (+ MCP at /mcp/) with uvicorn.

  rt-server [--host 127.0.0.1] [--port 8765] [--no-mcp]
Settings: RT_HOST, RT_PORT, RT_DATA_DIR, RT_API_KEY, RT_ALLOWED_DIRS, RT_ALLOWED_HOSTS, RT_PATH_MAP,
RT_TRANSCRIBE_CMD, RT_APPLY_CMD, RT_JOB_TIMEOUT, RT_SERVER_URL (see config.py / docs/interfaces.md).
Runs on macOS and Linux (native, or in a Linux container).
"""

from __future__ import annotations

import argparse

import uvicorn

from .config import settings


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=settings.host)
    ap.add_argument("--port", type=int, default=settings.port)
    ap.add_argument("--no-mcp", action="store_true", help="do not mount the MCP endpoint at /mcp/")
    a = ap.parse_args()
    settings.host, settings.port = a.host, a.port
    if a.host not in ("127.0.0.1", "localhost", "::1") and not settings.api_key:
        raise SystemExit(
            f"rt-server: refusing to listen on {a.host} without RT_API_KEY (the API and /mcp/ would be open "
            "to the network).\n"
            "  * Either set RT_API_KEY (clients send Authorization: Bearer <key>),\n"
            "  * or keep the server on 127.0.0.1 and forward the port. In a container: run rt-server on "
            "127.0.0.1:8765 inside it,\n    forward with `socat TCP-LISTEN:8766,fork,reuseaddr TCP:127.0.0.1:8765`, "
            "and publish only on the host loopback\n    (compose: ports: [\"127.0.0.1:8765:8766\"]). "
            "No key is needed then and nothing is exposed to the LAN.")
    from .api import create_app
    uvicorn.run(create_app(mount_mcp=not a.no_mcp), host=a.host, port=a.port, log_level="info")


if __name__ == "__main__":
    main()
