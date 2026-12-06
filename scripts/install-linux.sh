#!/usr/bin/env bash
# rt-transcriptor installer (Linux x86_64: AMD ROCm / NVIDIA CUDA GPUs, CPU fallback).
# Needs no root: it only checks system packages (ffmpeg, GPU driver, groups) and tells you what is missing.
#
#   scripts/install-linux.sh                 pipeline + server environments (locked versions)
#   scripts/install-linux.sh --prefetch      + download the pinned models (~4 GB)
#   scripts/install-linux.sh --llm           + local LLM for --mode model (llama.cpp build + Qwen3.5 9B GGUF, ~6 GB)
#   scripts/install-linux.sh --service       + systemd user service rt-transcriptor (port 8765)
#   scripts/install-linux.sh --skill         + link skill/rt-transcriptor into ~/.claude/skills
#   scripts/install-linux.sh --mcp           + register the MCP server in Claude Code (user scope)
#   scripts/install-linux.sh --gpu rocm|cuda|cpu   override the detected GPU profile
# Running it again is safe (idempotent); it restarts the service only with --service.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PREFETCH=0; LLM=0; SERVICE=0; SKILL=0; MCP=0; GPU=""
while (($#)); do case "$1" in
  --prefetch) PREFETCH=1;; --llm) PREFETCH=1; LLM=1;; --service) SERVICE=1;; --skill) SKILL=1;; --mcp) MCP=1;;
  --gpu) GPU="${2:-}"; shift;;
  *) echo "unknown option $1"; exit 2;; esac; shift; done

say() { printf '\033[36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!!\033[0m %s\n' "$*"; }
die() { printf '\033[31mxx\033[0m %s\n' "$*"; exit 1; }

# llama.cpp build for the "model" mode, pinned by tag and asset digest (GitHub release API, 2026-12-06)
LLAMA_TAG=b13024
declare -A LLAMA_ASSET=(
  [vulkan]="llama-b13024-bin-ubuntu-vulkan-x64.tar.gz 3b90130dd02ba0f51e7c31248d559f1e08353ea6a7fe77bd2693f97f0579b68f"
)
export HF_HUB_DISABLE_PROGRESS_BARS=1
CACHE="${RT_CACHE_DIR:-$HOME/.cache/rt-transcriptor}"
CONF="${XDG_CONFIG_HOME:-$HOME/.config}/rt-transcriptor"

# ---------------------------------------------------------------- checks (no changes yet)
[[ "$(uname -s)/$(uname -m)" == "Linux/x86_64" ]] || die "this installer is for Linux x86_64 (macOS: scripts/install.sh)"
for c in uv ffmpeg curl sha256sum tar; do command -v "$c" >/dev/null || die "$c is required (install it with your package manager; uv: https://docs.astral.sh/uv/)"; done
# (output captured first: with pipefail, `cmd | grep -q` fails when grep exits early and cmd gets SIGPIPE)
grep -q libmp3lame <<<"$(ffmpeg -hide_banner -encoders 2>/dev/null)" || warn "ffmpeg has no libmp3lame: the audio.mp3 copy will be skipped (use --no-mp3 or install an ffmpeg with lame)"

if [[ -z "$GPU" ]]; then
  if [[ -e /dev/kfd ]] && grep -qs 0x1002 /sys/class/drm/card*/device/vendor; then GPU=rocm
  elif command -v nvidia-smi >/dev/null && nvidia-smi -L >/dev/null 2>&1; then GPU=cuda
  else GPU=cpu; fi
fi
case "$GPU" in
  rocm)
    say "GPU profile: rocm (AMD; the ROCm runtime comes from pip, only the amdgpu driver is needed)"
    for g in render video; do [[ " $(id -nG) " == *" $g "* ]] || warn "user $USER is not in group '$g': the GPU is not accessible (sudo usermod -aG $g $USER, then log in again)"; done ;;
  cuda) say "GPU profile: cuda (NVIDIA)"; warn "NVIDIA is not validated yet (plan P5)";;
  cpu)  say "GPU profile: cpu (no supported GPU found): works, but ~10x slower";;
  *) die "--gpu must be rocm | cuda | cpu";;
esac
EXTRA=(); [[ "$GPU" != cpu ]] && EXTRA=(--extra "$GPU")

avail_gb=$(df -Pk "$HOME" | awk 'NR==2 {print int($4/1048576)}')
[[ -d "$ROOT/pipeline/.venv" ]] || (( avail_gb >= 35 )) || warn "only ${avail_gb} GB free in \$HOME: the GPU environment needs ~20 GB, models ~12 GB"

# ---------------------------------------------------------------- environments
say "pipeline: uv sync --locked ${EXTRA[*]}"
# always with the GPU extra: a plain `uv sync` / `uv run` would swap in the generic (CUDA) torch
(cd "$ROOT/pipeline" && uv sync --locked --no-dev "${EXTRA[@]}" --managed-python -p 3.13)
say "server: uv sync --locked"
(cd "$ROOT/server" && uv sync --locked --managed-python -p 3.13)

PY="$ROOT/pipeline/.venv/bin/python"
if [[ "$GPU" != cpu ]]; then
  "$PY" -c "import torch, sys; ok = torch.cuda.is_available(); print('   torch', torch.__version__, '| GPU:', torch.cuda.get_device_name(0) if ok else 'NOT AVAILABLE'); sys.exit(0 if ok else 1)" \
    || die "torch cannot use the GPU (driver / groups above, or try --gpu cpu)"
fi

TOKEN_OK=$("$PY" -c "from rt_pipeline.util import get_token; print('yes' if get_token() else 'no')")
if [[ "$TOKEN_OK" != yes ]]; then
  warn "No Hugging Face token found. Accept the terms of pyannote/speaker-diarization-community-1 on"
  warn "huggingface.co, then run: uvx hf auth login   (or put HF_TRANSCRIPTION_TOKEN=... into $CONF/env)"
fi

# ---------------------------------------------------------------- models
if (( PREFETCH )); then
  [[ "$TOKEN_OK" == yes ]] || die "--prefetch needs the Hugging Face token (gated pyannote model), see above"
  say "prefetching pinned models"
  LLM=$LLM "$PY" - <<'EOF'
import os
from huggingface_hub import snapshot_download
import whisper
from rt_pipeline.config import MODEL_REVISIONS, WHISPER_CHECKPOINTS, WHISPER_DIR
from rt_pipeline.util import get_token
for repo in ("pyannote/speaker-diarization-community-1", "ihnatov-yuri/parakeet-tdt-0.6b-v3-uk"):
    print("  ", repo, snapshot_download(repo, revision=MODEL_REVISIONS[repo], token=get_token()))
url = whisper._MODELS["turbo"]
assert url.split("/")[-2] == WHISPER_CHECKPOINTS["turbo"], "openai-whisper checkpoint URL is not the pinned one"
print("   openai-whisper turbo", whisper._download(url, str(WHISPER_DIR), in_memory=False))  # sha256-checked
if os.environ.get("LLM") == "1":
    from rt_pipeline.llm.llamacpp import gguf_path
    print("   GGUF", gguf_path("unsloth/Qwen3.5-9B-GGUF"))
EOF
fi

if (( LLM )); then
  # Vulkan build for AMD and as the portable default (CUDA build: plan P5)
  read -r asset digest <<<"${LLAMA_ASSET[vulkan]}"
  dest="$CACHE/llama.cpp/$LLAMA_TAG"
  if [[ -x "$dest/llama-server" ]]; then
    say "llama.cpp $LLAMA_TAG already installed"
  else
    command -v vulkaninfo >/dev/null && grep -q deviceName <<<"$(vulkaninfo --summary 2>/dev/null)" \
      || warn "no working Vulkan driver found (vulkaninfo): install mesa's Vulkan driver (RADV) for the local LLM on the GPU"
    say "llama.cpp $LLAMA_TAG ($asset)"
    tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
    curl -sSfL -o "$tmp/$asset" "https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_TAG/$asset"
    echo "$digest  $tmp/$asset" | sha256sum -c --quiet - || die "llama.cpp download: sha256 mismatch"
    mkdir -p "$tmp/x" && tar xzf "$tmp/$asset" -C "$tmp/x"
    src=$(dirname "$(find "$tmp/x" -name llama-server -type f | head -1)")
    mkdir -p "$(dirname "$dest")" && rm -rf "${dest:?}.new" && mv "$src" "$dest.new" && rm -rf "${dest:?}" && mv "$dest.new" "$dest"
  fi
  missing=$(ldd "$dest/llama-server" | grep "not found" || true)
  [[ -z "$missing" ]] || die "llama-server misses libraries: $missing"
  "$dest/llama-server" --list-devices 2>&1 | grep -E "^\s+\S+:" | sed 's/^/   /' || true
fi

# ---------------------------------------------------------------- service
if (( SERVICE )); then
  OFFLINE_ENV=""
  if HF_HUB_OFFLINE=1 "$PY" -c "
from huggingface_hub import snapshot_download
from rt_pipeline.config import MODEL_REVISIONS
for r in ('pyannote/speaker-diarization-community-1', 'ihnatov-yuri/parakeet-tdt-0.6b-v3-uk'):
    snapshot_download(r, revision=MODEL_REVISIONS[r])" 2>/dev/null; then
    OFFLINE_ENV="Environment=HF_HUB_OFFLINE=1"
    say "pinned models are cached: the service runs with HF_HUB_OFFLINE=1"
  else
    warn "pinned models not fully cached (run with --prefetch): the service may download them on first use"
  fi
  mkdir -p "$CONF" && chmod 700 "$CONF"
  # settings and secrets (RT_API_KEY, HF_TRANSCRIPTION_TOKEN, RT_ALLOWED_DIRS, ...): KEY=VALUE lines
  [[ -f "$CONF/env" ]] || printf '# rt-transcriptor service settings (systemd EnvironmentFile), e.g.\n# RT_API_KEY=...\n' > "$CONF/env"
  if [[ -n "${RT_API_KEY:-}" ]]; then
    grep -v '^RT_API_KEY=' "$CONF/env" > "$CONF/env.new" || true
    printf 'RT_API_KEY=%s\n' "$RT_API_KEY" >> "$CONF/env.new" && mv "$CONF/env.new" "$CONF/env"
  fi
  chmod 600 "$CONF/env"
  UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"; mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/rt-transcriptor.service" <<EOF
[Unit]
Description=rt-transcriptor (local transcription service, HTTP + MCP on 127.0.0.1:8765)
After=network.target

[Service]
ExecStart=$ROOT/server/.venv/bin/rt-server
WorkingDirectory=%h
EnvironmentFile=-$CONF/env
# the pipeline looks for its settings (HF token) under \$XDG_CONFIG_HOME: same folder as above
Environment=XDG_CONFIG_HOME=$(dirname "$CONF")
Environment=PATH=/usr/local/bin:/usr/bin:/bin
$OFFLINE_ENV
Restart=on-failure
RestartSec=30
# rt-server stops the running pipeline itself; the cgroup is killed after that
TimeoutStopSec=40
MemoryHigh=15G
MemoryMax=16G
LimitNOFILE=4096

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  # note: a restart stops a running job (it is marked failed; re-run it with POST /jobs/{id}/rerun)
  systemctl --user enable rt-transcriptor.service >/dev/null 2>&1
  systemctl --user restart rt-transcriptor.service
  for _ in $(seq 1 30); do curl -sf http://127.0.0.1:8765/health >/dev/null && break; sleep 1; done
  curl -sf http://127.0.0.1:8765/health >/dev/null && say "service running: http://127.0.0.1:8765 (logs: journalctl --user -u rt-transcriptor)" \
    || warn "service did not answer on :8765 yet: journalctl --user -u rt-transcriptor -n 50"
  if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]]; then
    warn "the service runs only while you are logged in. To start it at boot, run once: sudo loginctl enable-linger $USER"
  fi
fi

if (( SKILL )); then
  mkdir -p ~/.claude/skills
  ln -sfn "$ROOT/skill/rt-transcriptor" ~/.claude/skills/rt-transcriptor
  say "skill linked: ~/.claude/skills/rt-transcriptor -> $ROOT/skill/rt-transcriptor"
fi

if (( MCP )); then
  if command -v claude >/dev/null; then
    claude mcp remove --scope user rt-transcriptor >/dev/null 2>&1 || true
    claude mcp add --scope user rt-transcriptor ${RT_API_KEY:+-e RT_API_KEY="$RT_API_KEY"} -- "$ROOT/server/.venv/bin/rt-mcp"
    say "MCP server registered in Claude Code (stdio, talks to http://127.0.0.1:8765)"
  else
    warn "claude CLI not found; add manually: claude mcp add --scope user rt-transcriptor -- $ROOT/server/.venv/bin/rt-mcp"
  fi
fi
say "done. Start manually with: $ROOT/server/.venv/bin/rt-server"
