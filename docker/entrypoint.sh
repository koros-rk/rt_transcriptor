#!/bin/bash
# Container entry point.
#   serve (default)   rt-server on 127.0.0.1:8765 inside the container; socat forwards
#                     0.0.0.0:8766 -> 127.0.0.1:8765 so that compose can publish it on the HOST
#                     loopback only (127.0.0.1:8765). The server itself never listens on a
#                     non-local address, so it needs no RT_API_KEY and nothing reaches the LAN.
#   anything else     run that command (rt-prefetch, rt-transcribe, hf auth login, bash, ...)
set -euo pipefail
mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$HF_HOME" "$RT_CACHE_DIR" 2>/dev/null || true
for d in /models /data; do
  [[ -w $d ]] || { echo "rt-transcriptor: $d is not writable for uid $(id -u) (create the host folder and own it, see docs/operations.md)" >&2; exit 1; }
done

gpu_check() {
  case "${RT_GPU:-cpu}" in
    rocm)
      if [[ ! -r /dev/kfd || ! -w /dev/kfd ]]; then
        echo "rt-transcriptor: WARNING /dev/kfd is not accessible (devices not passed, or RT_RENDER_GID / RT_VIDEO_GID" \
             "do not match the host's render/video groups): speech models will run on the CPU" >&2
      fi ;;
    cuda)
      command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1 \
        || echo "rt-transcriptor: WARNING no NVIDIA GPU visible (gpus: all + NVIDIA container toolkit)" >&2 ;;
  esac
}

if [[ "${1:-serve}" == serve ]]; then
  gpu_check
  # all models are pinned: once they are cached, keep the service off the network so that a
  # missing model fails fast instead of starting a multi-GB download inside a job
  if rt-prefetch --check >/dev/null 2>&1; then
    export HF_HUB_OFFLINE=1
  else
    echo "rt-transcriptor: models not fully cached; run once:" \
         "docker compose -f docker/compose.yaml run --rm rt rt-prefetch [--llm]" >&2
  fi
  socat TCP-LISTEN:8766,fork,reuseaddr,bind=0.0.0.0 "TCP:127.0.0.1:${RT_PORT:-8765}" &
  exec rt-server --host 127.0.0.1 --port "${RT_PORT:-8765}"
fi
exec "$@"
