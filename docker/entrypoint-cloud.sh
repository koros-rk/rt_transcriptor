#!/bin/bash
# Hosted rt-server behind the platform's proxy. rt-server refuses a public address without
# RT_API_KEY; admin routes (/jobs, /docs) are refused for everything that came from outside. /mcp/
# exists only with RT_PUBLIC_URL, for people's agents that log in with the bot's accounts.
set -euo pipefail
umask 077
mkdir -p "$RT_DATA_DIR"
[[ -w $RT_DATA_DIR ]] || { echo "rt-transcriptor: $RT_DATA_DIR is not writable for uid $(id -u)" >&2; exit 1; }
# Railway names the public host itself; its health checks come with a host of their own
export RT_ALLOWED_HOSTS="${RT_ALLOWED_HOSTS:-${RAILWAY_PUBLIC_DOMAIN:-},${RAILWAY_PRIVATE_DOMAIN:-},healthcheck.railway.app}"
export RT_PORT="${PORT:-8080}"
if [[ -z "${RT_API_KEY:-}" ]]; then  # for admin calls from a shell inside the container
  [[ -s $RT_DATA_DIR/api_key ]] || od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > "$RT_DATA_DIR/api_key"
  RT_API_KEY="$(cat "$RT_DATA_DIR/api_key")"; export RT_API_KEY
fi
if [[ $# -gt 0 ]]; then exec "$@"; fi
exec rt-server --host 0.0.0.0 --port "$RT_PORT"
