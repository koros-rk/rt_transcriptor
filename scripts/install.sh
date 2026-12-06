#!/bin/zsh
# rt-transcriptor installer (macOS / Apple Silicon).
#
#   scripts/install.sh                 install pipeline + server environments (locked versions)
#   scripts/install.sh --prefetch      + download the pinned models (~4 GB, + ~6 GB with --llm)
#   scripts/install.sh --llm           + also prefetch the default local LLM (Qwen3.5 9B) for --mode model
#   scripts/install.sh --skill         + link skill/rt-transcriptor into ~/.claude/skills
#   scripts/install.sh --launchd       + run rt-server at login (LaunchAgent, port 8765)
#   scripts/install.sh --mcp           + register the MCP server in Claude Code (user scope)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PREFETCH=0; LLM=0; SKILL=0; LAUNCHD=0; MCP=0
for a in "$@"; do case "$a" in
  --prefetch) PREFETCH=1;; --llm) PREFETCH=1; LLM=1;; --skill) SKILL=1;; --launchd) LAUNCHD=1;; --mcp) MCP=1;;
  *) echo "unknown option $a"; exit 2;; esac; done

say() { print -P "%F{cyan}==>%f $*"; }
[[ "$(uname -s)/$(uname -m)" == "Darwin/arm64" ]] || { echo "Only Apple Silicon macOS is implemented (see pipeline/src/rt_pipeline/platforms)."; exit 1; }
command -v uv >/dev/null || { echo "uv is required: brew install uv"; exit 1; }
command -v ffmpeg >/dev/null || { echo "ffmpeg is required: brew install ffmpeg"; exit 1; }

say "pipeline: uv sync --locked"
(cd "$ROOT/pipeline" && uv sync --locked)
say "server: uv sync --locked"
# a uv-managed interpreter: the LaunchAgent must not depend on whatever python is first on PATH
(cd "$ROOT/server" && uv sync --locked --managed-python)

TOKEN_OK=$(cd "$ROOT/pipeline" && .venv/bin/python -c "from rt_pipeline.util import get_token; print('yes' if get_token() else 'no')")
if [[ "$TOKEN_OK" != yes ]]; then
  echo "!! No Hugging Face token found. Accept the terms of pyannote/speaker-diarization-community-1 on"
  echo "   huggingface.co, then either export HF_TRANSCRIPTION_TOKEN in ~/.zshrc or run: uvx hf auth login"
fi

if (( PREFETCH )); then
  [[ "$TOKEN_OK" == yes ]] || { echo "!! --prefetch needs the Hugging Face token (gated pyannote model), see above"; exit 1; }
  say "prefetching pinned models"
  (cd "$ROOT/pipeline" && LLM=$LLM .venv/bin/python - <<'EOF'
import os
from rt_pipeline.config import MODEL_REVISIONS
from rt_pipeline.util import get_token
from huggingface_hub import snapshot_download
need = ["pyannote/speaker-diarization-community-1", "mlx-community/whisper-large-v3-turbo",
        "ihnatov-yuri/parakeet-tdt-0.6b-v3-uk"]
if os.environ.get("LLM") == "1":
    need.append("mlx-community/Qwen3.5-9B-MLX-4bit")
for repo in need:
    print("  ", repo, snapshot_download(repo, revision=MODEL_REVISIONS[repo], token=get_token()))
EOF
  )
fi

if (( SKILL )); then
  mkdir -p ~/.claude/skills
  ln -sfn "$ROOT/skill/rt-transcriptor" ~/.claude/skills/rt-transcriptor
  say "skill linked: ~/.claude/skills/rt-transcriptor -> $ROOT/skill/rt-transcriptor"
fi

if (( LAUNCHD )); then
  # All models are pinned to commit hashes and the pipeline runs fully offline once they are in
  # the HF cache (checked 2026-12-05): keep the service from contacting the Hub at all, so a
  # missing model fails fast instead of starting a multi-GB download inside a job.
  OFFLINE_ENV=""
  if (cd "$ROOT/pipeline" && HF_HUB_OFFLINE=1 .venv/bin/python -c "
from huggingface_hub import snapshot_download
from rt_pipeline.config import MODEL_REVISIONS
for r in ('pyannote/speaker-diarization-community-1', 'mlx-community/whisper-large-v3-turbo', 'ihnatov-yuri/parakeet-tdt-0.6b-v3-uk'):
    snapshot_download(r, revision=MODEL_REVISIONS[r])" 2>/dev/null); then
    OFFLINE_ENV=$'\n    <key>HF_HUB_OFFLINE</key><string>1</string>'
    say "pinned models are cached: the service runs with HF_HUB_OFFLINE=1"
  else
    echo "!! pinned models not fully cached (run with --prefetch): the service may download them on first use"
  fi
  PL=~/Library/LaunchAgents/com.rt-transcriptor.server.plist
  mkdir -p ~/Library/LaunchAgents ~/Library/Logs
  x() { local s=${1//&/&amp;}; s=${s//</&lt;}; print -r -- "${s//>/&gt;}"; }  # XML-escape paths
  EXTRA_ENV=""
  [[ -n "${RT_API_KEY:-}" ]] && EXTRA_ENV=$'\n'"    <key>RT_API_KEY</key><string>$(x "$RT_API_KEY")</string>"
  cat > "$PL" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.rt-transcriptor.server</string>
  <key>ProgramArguments</key><array><string>$(x "$ROOT")/server/.venv/bin/rt-server</string></array>
  <key>WorkingDirectory</key><string>$(x "$HOME")</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>$OFFLINE_ENV$EXTRA_ENV
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <!-- time for rt-server to stop the running pipeline before launchd sends SIGKILL -->
  <key>ExitTimeOut</key><integer>40</integer>
  <key>SoftResourceLimits</key><dict><key>NumberOfFiles</key><integer>4096</integer></dict>
  <key>StandardOutPath</key><string>$(x "$HOME")/Library/Logs/rt-transcriptor.log</string>
  <key>StandardErrorPath</key><string>$(x "$HOME")/Library/Logs/rt-transcriptor.log</string>
</dict></plist>
EOF
  chmod 600 "$PL"  # may hold RT_API_KEY
  plutil -lint "$PL" >/dev/null
  # note: reloading stops a running job (it is marked failed; re-run it with POST /jobs/{id}/rerun)
  SVC="gui/$(id -u)/com.rt-transcriptor.server"
  launchctl bootout "$SVC" 2>/dev/null || true
  # bootout is asynchronous: bootstrapping while the old instance still stops fails with
  # "Bootstrap failed: 5: Input/output error" (seen 2026-12-05); wait up to ExitTimeOut + 5 s
  for _ in {1..45}; do launchctl print "$SVC" >/dev/null 2>&1 || break; sleep 1; done
  launchctl bootstrap "gui/$(id -u)" "$PL" || { sleep 3; launchctl bootstrap "gui/$(id -u)" "$PL"; }
  say "LaunchAgent loaded: http://127.0.0.1:8765 (log: ~/Library/Logs/rt-transcriptor.log)"
fi

if (( MCP )); then
  if command -v claude >/dev/null; then
    # idempotent: `claude mcp add` refuses an existing name
    claude mcp remove --scope user rt-transcriptor >/dev/null 2>&1 || true
    claude mcp add --scope user rt-transcriptor ${RT_API_KEY:+-e RT_API_KEY="$RT_API_KEY"} -- "$ROOT/server/.venv/bin/rt-mcp"
    say "MCP server registered in Claude Code (stdio, talks to http://127.0.0.1:8765)"
  else
    echo "claude CLI not found; add manually: claude mcp add --scope user rt-transcriptor -- $ROOT/server/.venv/bin/rt-mcp"
  fi
fi
say "done. Start manually with: $ROOT/server/.venv/bin/rt-server"
