# Deploying rt-transcriptor (macOS, Apple Silicon)

Prerequisites: `brew install uv ffmpeg`; a Hugging Face account with the terms of
`pyannote/speaker-diarization-community-1` accepted, and its token either in
`HF_TRANSCRIPTION_TOKEN` (e.g. exported in `~/.zshrc`) or saved by `uvx hf auth login`.
Never print or paste the token into chat.

```bash
cd ~/Documents/rt_transcriptor
scripts/install.sh --prefetch            # envs with pinned versions + ~4 GB of pinned models
scripts/install.sh --llm                 # + Qwen3.5 9B (~6 GB) for mode=model
scripts/install.sh --skill               # link this skill into ~/.claude/skills
scripts/install.sh --launchd             # start rt-server at login on 127.0.0.1:8765
scripts/install.sh --mcp                 # register the stdio MCP server in Claude Code
```

Manual start: `server/.venv/bin/rt-server [--port 8765]`. Stop the LaunchAgent:
`launchctl bootout gui/$(id -u)/com.rt-transcriptor.server`. Log: `~/Library/Logs/rt-transcriptor.log`.

Pipeline only (no server): `pipeline/.venv/bin/rt-transcribe <file> [-o DIR] [--mode model]`,
then `rt-apply-edits <DIR> edits.json` for agent edits.

Exposing beyond localhost: set `RT_API_KEY` (required for a non-local `RT_HOST`) and consider
`RT_ALLOWED_DIRS`. Uploads (`POST /jobs`) are the way for remote clients.

Versions are pinned (`pipeline/uv.lock`, `server/uv.lock`, `MODEL_REVISIONS` in
`pipeline/src/rt_pipeline/config.py`); `uv sync --locked` refuses to drift. To upgrade, see README.
