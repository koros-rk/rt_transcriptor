#!/bin/bash
# Hosted rt-server behind the platform's proxy. rt-server refuses a public address without
# RT_API_KEY; admin routes (/jobs, /mcp, /docs) are refused for everything that came from outside.
set -euo pipefail
umask 077
mkdir -p "$RT_DATA_DIR"
[[ -w $RT_DATA_DIR ]] || { echo "rt-transcriptor: $RT_DATA_DIR is not writable for uid $(id -u)" >&2; exit 1; }
# Render names the public host itself
export RT_ALLOWED_HOSTS="${RT_ALLOWED_HOSTS:-${RENDER_EXTERNAL_HOSTNAME:-}}"
export RT_PORT="${PORT:-10000}"
export RT_SERVER_URL="http://127.0.0.1:${RT_PORT}"
if [[ $# -gt 0 ]]; then exec "$@"; fi
exec rt-server --host 0.0.0.0 --port "$RT_PORT"
