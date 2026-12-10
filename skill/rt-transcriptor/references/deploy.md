# Installing rt-transcriptor

Three supported setups. Pick by `uname -s` and the user's wish (native or container on Linux).
The native installers are idempotent (re-run them after a `git pull` or to repair) and need
**no administrator rights**: they only check system prerequisites and tell you what is missing.
Day-to-day operation: `services.md`.

| | macOS (Apple Silicon) | Linux x86_64, native | Linux x86_64, Docker |
|---|---|---|---|
| status | validated | validated on AMD (ROCm); NVIDIA wired, not validated | same pipeline as native Linux, in a container |
| speech models on | Apple GPU (MLX + MPS) | AMD GPU (ROCm) · NVIDIA (CUDA) · CPU | the host's GPU passed into the container (see `docker/compose.yaml`) |
| local LLM (model mode) on | Apple GPU (MLX) | GPU via llama.cpp (Vulkan) | GPU via the llama.cpp build in the image |
| install | `scripts/install.sh` | `scripts/install-linux.sh` | `docker compose -f docker/compose.yaml up -d` |
| service | LaunchAgent | systemd user unit | container `rt-transcriptor` (service `rt`) |
| disk | ~15 GB | ~35 GB (ROCm runtime ~18 GB) | image + `/models` volume |

Not supported: Windows (native), Docker on Windows / WSL2, Docker Desktop on a Mac (MLX does not
run in a container — a Mac always uses the native service). Say so rather than improvising.

## Common to all: the Hugging Face token

Diarization uses the gated model `pyannote/speaker-diarization-community-1`: the user needs a
Hugging Face account, must accept that model's terms on its page, and create a read token.
Native: the token is found, in this order: `HF_TRANSCRIPTION_TOKEN` or `HF_TOKEN` in the
environment → the `hf auth login` file (`~/.cache/huggingface/token`) → macOS:
`HF_TRANSCRIPTION_TOKEN` exported in `~/.zshrc` / Linux: a `HF_TRANSCRIPTION_TOKEN=...` line in the
service settings file (`services.md`). Docker: the container's environment, set the way
`docker/compose.yaml` describes (an env file next to it — never on the command line).
**Never print the token, put it on a command line, or ask the user to paste it into chat**: let
the user run `uvx hf auth login` or edit the settings / env file themselves.
Without it the installers warn and continue; jobs fail with "No Hugging Face token" until it is set.

## macOS (Apple Silicon)

Prerequisites: `brew install uv ffmpeg`.

```bash
cd "$RT"                                 # the repo (see SKILL.md)
scripts/install.sh --prefetch            # envs with pinned versions + ~4 GB of pinned models
scripts/install.sh --llm                 # + Qwen3.5 9B (~6 GB) for mode=model (implies --prefetch)
scripts/install.sh --skill               # link this skill into ~/.claude/skills
scripts/install.sh --launchd             # start rt-server at login on 127.0.0.1:8765
scripts/install.sh --mcp                 # register the stdio MCP server in Claude Code (user scope)
```
Flags combine: `scripts/install.sh --llm --skill --launchd --mcp` is the full setup. With an API
key in the environment (`RT_API_KEY=… scripts/install.sh --launchd --mcp`) the LaunchAgent plist
(mode 600) and the MCP registration carry it.

## Linux (x86_64), native

Prerequisites (checked, never installed — `sudo` is the user's call):
- `uv` (https://docs.astral.sh/uv/), `ffmpeg` (with libmp3lame for the mp3 copy), `curl`;
- AMD: the in-kernel `amdgpu` driver and the user in the `render` and `video` groups
  (`sudo usermod -aG render,video $USER`, then log in again). No system ROCm: the ROCm runtime
  comes with the Python environment;
- NVIDIA: the proprietary driver (`nvidia-smi` works);
- local LLM: a Vulkan driver (mesa RADV for AMD; check `vulkaninfo --summary`).

```bash
cd "$RT"
scripts/install-linux.sh --llm --service --skill --mcp    # full setup
scripts/install-linux.sh --prefetch                        # envs + speech models only
scripts/install-linux.sh --gpu cpu ...                     # override the detected profile (rocm|cuda|cpu)
```
Never run a plain `uv sync` / `uv run` in `pipeline/`: without the installer's `--extra rocm`
(or `cuda`) it swaps in the generic torch build and the GPU is lost (the pipeline then logs
"a GPU is present but torch … cannot use it" and runs on CPU). Re-run the installer to repair.
The service runs while the user is logged in; to start it at boot the owner runs once:
`sudo loginctl enable-linger $USER`.

## Linux (x86_64), Docker

Prerequisites: Docker Engine with the compose plugin on a Linux host (not Docker Desktop on
Windows/WSL2 or macOS); GPU access for containers — AMD: `/dev/kfd` and `/dev/dri` (the user in
the `render`/`video` groups), NVIDIA: the NVIDIA Container Toolkit. `docker/compose.yaml` holds the
device mappings, volumes and environment; read it before changing anything.

```bash
cd "$RT"
docker compose -f docker/compose.yaml build                          # build the image
docker compose -f docker/compose.yaml run --rm rt rt-prefetch        # speech models into /models (~4 GB)
docker compose -f docker/compose.yaml run --rm rt rt-prefetch --llm  # + Qwen3.5 9B for mode=model
docker compose -f docker/compose.yaml up -d                          # start (builds if needed)
mkdir -p ~/.claude/skills && ln -sfn "$RT/skill/rt-transcriptor" ~/.claude/skills/rt-transcriptor   # optional: this skill
```
Volumes: `/models` (Hugging Face + rt caches), `/data` (jobs, `jobs.sqlite`), `/work` (the host
folder with recordings — the only place `from-path` jobs read, `RT_ALLOWED_DIRS=/work`). The port
is published on the host loopback only: `127.0.0.1:8765`. For file paths see `services.md`
"Docker: files and paths".

MCP registration (on the host, in Claude Code), either:
```bash
claude mcp add --transport http --scope user rt-transcriptor http://127.0.0.1:8765/mcp/
claude mcp add --scope user rt-transcriptor -- docker exec -i rt-transcriptor rt-mcp
```
With an API key: set `RT_API_KEY` in the container environment (compose env file); the stdio
variant inherits it; for the HTTP variant the client must send `Authorization: Bearer <key>`.

## Verify (any setup)

```bash
curl -s http://127.0.0.1:8765/health
```
Expect `"status": "ok"` and `pipeline.platform` = `mac` / `linux`, `pipeline.gpu` naming the GPU
(or `profile: cpu`), and on Linux `pipeline.vendor`. Then a short test job through MCP
`transcribe_file` or `POST /jobs/from-path` (native: any recording under the home folder; Docker:
a recording in the `/work` folder, passed as `/work/<name>`).
`"pipeline": {"error": ...}` → the server runs but the pipeline environment is broken → re-run the
installer / rebuild the image and read its output.

A newly registered MCP server appears in Claude Code only after a restart / new session.

## Update

```bash
cd "$RT" && git pull
scripts/install.sh --launchd                               # macOS (restarts the LaunchAgent)
scripts/install-linux.sh --service                         # Linux native (restarts the systemd unit)
docker compose -f docker/compose.yaml up -d --build        # Linux Docker (rebuilds, recreates the container)
```
A restart marks a running job `failed` ("interrupted by server shutdown", or "… restart" after
an unclean stop): check `GET /health` (`running`, `queued`) first. Versions are pinned
(`pipeline/uv.lock`, `server/uv.lock`, `MODEL_REVISIONS` / `WHISPER_CHECKPOINTS` / `GGUF_MODELS` in
`pipeline/src/rt_pipeline/config.py`, the llama.cpp tag + sha256 in the installers and the
Dockerfile); `uv sync --locked` refuses to drift.

## Uninstall

Service and registration first, then (only if the user wants it) the data:
- macOS: `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server; rm ~/Library/LaunchAgents/com.rt-transcriptor.server.plist`
- Linux native: `systemctl --user disable --now rt-transcriptor; rm ~/.config/systemd/user/rt-transcriptor.service; systemctl --user daemon-reload`
- Linux Docker: `docker compose -f docker/compose.yaml down` (keeps the volumes; `down -v` also
  deletes named volumes with models and jobs — ask first; bind-mounted host folders stay)
- all: `claude mcp remove --scope user rt-transcriptor`; remove the skill link
  (`~/.claude/skills/rt-transcriptor`, a symlink — remove the link, not the repo).

Data (ask first, it holds the user's recordings and transcripts): native jobs in
`~/.local/share/rt-transcriptor`; models in `~/.cache/huggingface` and `~/.cache/rt-transcriptor`;
Linux settings in `~/.config/rt-transcriptor`. Docker: the `/data` and `/models` volumes.
