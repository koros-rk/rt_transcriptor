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
(cd "$ROOT/server" && uv sync --locked)

TOKEN_OK=$(cd "$ROOT/pipeline" && .venv/bin/python -c "from rt_pipeline.util import get_token; print('yes' if get_token() else 'no')")
if [[ "$TOKEN_OK" != yes ]]; then
  echo "!! No Hugging Face token found. Accept the terms of pyannote/speaker-diarization-community-1 on"
  echo "   huggingface.co, then either export HF_TRANSCRIPTION_TOKEN in ~/.zshrc or run: uvx hf auth login"
fi

if (( PREFETCH )); then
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
  PL=~/Library/LaunchAgents/com.rt-transcriptor.server.plist
  mkdir -p ~/Library/LaunchAgents ~/Library/Logs
  cat > "$PL" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.rt-transcriptor.server</string>
  <key>ProgramArguments</key><array><string>$ROOT/server/.venv/bin/rt-server</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/rt-transcriptor.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/rt-transcriptor.log</string>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/com.rt-transcriptor.server" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PL"
  say "LaunchAgent loaded: http://127.0.0.1:8765 (log: ~/Library/Logs/rt-transcriptor.log)"
fi

if (( MCP )); then
  if command -v claude >/dev/null; then
    claude mcp add --scope user rt-transcriptor -- "$ROOT/server/.venv/bin/rt-mcp"
    say "MCP server registered in Claude Code (stdio, talks to http://127.0.0.1:8765)"
  else
    echo "claude CLI not found; add manually: claude mcp add --scope user rt-transcriptor -- $ROOT/server/.venv/bin/rt-mcp"
  fi
fi
say "done. Start manually with: $ROOT/server/.venv/bin/rt-server"
