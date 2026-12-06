# Deploying rt-transcriptor (macOS, Apple Silicon)

Prerequisites: `brew install uv ffmpeg`; a Hugging Face account with the terms of
`pyannote/speaker-diarization-community-1` accepted, and its token in `HF_TRANSCRIPTION_TOKEN`
(or `HF_TOKEN`) — e.g. exported in `~/.zshrc`, which the pipeline also reads via `zsh -ic`, so
the LaunchAgent finds it — or saved by `uvx hf auth login` (`~/.cache/huggingface/token`).
Never print the token, put it on a command line, or ask the user to paste it into chat: let
the user run `uvx hf auth login` or edit `~/.zshrc` themselves.

```bash
cd "$RT"                                 # the repo (see SKILL.md)
scripts/install.sh --prefetch            # envs with pinned versions + ~4 GB of pinned models
scripts/install.sh --llm                 # + Qwen3.5 9B (~6 GB) for mode=model (implies --prefetch)
scripts/install.sh --skill               # link this skill into ~/.claude/skills
scripts/install.sh --launchd             # start rt-server at login on 127.0.0.1:8765
scripts/install.sh --mcp                 # register the stdio MCP server in Claude Code (user scope)
```
Flags combine (`scripts/install.sh --prefetch --skill --launchd --mcp`). The installer warns
"No Hugging Face token found" but continues; jobs then fail until the token is set.
A newly registered MCP server appears in Claude Code only after a restart / new session.

LaunchAgent `com.rt-transcriptor.server` (log `~/Library/Logs/rt-transcriptor.log`):
- restart (after a code update or crash): `launchctl kickstart -k gui/$(id -u)/com.rt-transcriptor.server`
- state: `launchctl print gui/$(id -u)/com.rt-transcriptor.server | head -30`
- stop: `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server`
- a restart marks running jobs `failed` ("interrupted by server restart"): check `GET /health`
  (`running`, `queued`) first.

Manual start (no LaunchAgent): `server/.venv/bin/rt-server [--host 127.0.0.1] [--port 8765] [--no-mcp]`.

Pipeline only (no server): `pipeline/.venv/bin/rt-transcribe <file> [-o DIR] [--mode model] [--speakers N] ...`
(default DIR: `<file stem>_transcript/` next to the input), then
`pipeline/.venv/bin/rt-apply-edits <DIR> edits.json` for agent edits.

Exposing beyond localhost: set `RT_API_KEY` (required for a non-local `RT_HOST`) and consider
`RT_ALLOWED_DIRS`. Run the installer with the key in the environment
(`RT_API_KEY=… scripts/install.sh --launchd --mcp`): the LaunchAgent plist (mode 600) and the
stdio MCP registration then carry it. Other `RT_*` settings: add them to the plist's
`EnvironmentVariables` and re-bootstrap.
Uploads (`POST /jobs`) are the way for remote clients.

Versions are pinned (`pipeline/uv.lock`, `server/uv.lock`, `MODEL_REVISIONS` in
`pipeline/src/rt_pipeline/config.py`); `uv sync --locked` refuses to drift. To upgrade, see README.
