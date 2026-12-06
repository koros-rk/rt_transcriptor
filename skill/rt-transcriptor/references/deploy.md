# Installing rt-transcriptor

Three supported setups. Pick by `uname -s` / OS; each installer is idempotent (re-run it after a
`git pull` or to repair) and needs **no administrator rights**: it only checks system
prerequisites and tells you what is missing. Day-to-day operation: `services.md`.

| | macOS (Apple Silicon) | Linux x86_64 | Windows 10 / 11 x64 |
|---|---|---|---|
| status | validated | validated on AMD (ROCm); NVIDIA wired, not validated | **not validated on hardware yet** (runs with `RT_EXPERIMENTAL_PLATFORM=1`) |
| speech models on | Apple GPU (MLX + MPS) | AMD GPU (ROCm) · NVIDIA (CUDA) · CPU | NVIDIA (CUDA) · CPU (AMD/Intel GPUs: no PyTorch GPU build for Windows) |
| local LLM (model mode) on | Apple GPU (MLX) | GPU via llama.cpp (Vulkan) | GPU via llama.cpp (CUDA on NVIDIA, Vulkan otherwise) |
| installer | `scripts/install.sh` | `scripts/install-linux.sh` | `scripts\install-windows.ps1` |
| service | LaunchAgent | systemd user unit | scheduled task at logon (fallback: Startup shortcut) |
| disk | ~15 GB | ~35 GB (ROCm runtime ~18 GB) | ~25 GB |

## Common to all: the Hugging Face token

Diarization uses the gated model `pyannote/speaker-diarization-community-1`: the user needs a
Hugging Face account, must accept that model's terms on its page, and create a read token.
The token is found, in this order: `HF_TRANSCRIPTION_TOKEN` or `HF_TOKEN` in the environment →
the `hf auth login` file (`~/.cache/huggingface/token`, Windows `%USERPROFILE%\.cache\huggingface\token`)
→ macOS: `HF_TRANSCRIPTION_TOKEN` exported in `~/.zshrc` / Linux and Windows: a
`HF_TRANSCRIPTION_TOKEN=...` line in the service settings file (`services.md`).
**Never print the token, put it on a command line, or ask the user to paste it into chat**: let
the user run `uvx hf auth login` themselves (it asks for the token interactively).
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

## Linux (x86_64)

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

## Windows 10 / 11 (x64)

Status: written and statically checked, **not yet run on a Windows machine**. Say so to the user,
and verify each step's output instead of assuming success.

Prerequisites (in a normal, non-admin PowerShell; open a new terminal afterwards):
```powershell
winget install astral-sh.uv
winget install Gyan.FFmpeg
```
- NVIDIA GPU: a current driver (`nvidia-smi` works). Other GPUs: speech runs on CPU (slow,
  roughly realtime or slower), the local LLM still uses the GPU through Vulkan.
- Keep the repo in a short path (e.g. `C:\rt_transcriptor`) unless an administrator enabled
  long paths (the installer warns).
- Windows blocks unsigned scripts by default: start the installer with `-ExecutionPolicy Bypass`
  (this run only; it changes no system setting).

```powershell
cd C:\rt_transcriptor        # the repo
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Llm -Service -Skill -Mcp   # full setup
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Prefetch                   # envs + speech models only
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Gpu cpu ...                # override detection (auto|cuda|cpu)
```
What it does: checks; `uv sync --locked` (`--extra cuda` on NVIDIA); prefetches the pinned
models (pyannote, Parakeet UK, openai-whisper turbo, Qwen3.5 9B GGUF with `-Llm`); installs the
pinned llama.cpp build (`b13024`, sha256-checked) into `%USERPROFILE%\.cache\rt-transcriptor\llama.cpp`;
writes the settings file `%APPDATA%\rt-transcriptor\env`; registers the scheduled task
`rt-transcriptor` (at logon of this user, restarts up to 3× after a crash, no console window)
or, if task registration is refused, a Startup-folder shortcut; links the skill as a directory
junction; registers the MCP server (`server\.venv\Scripts\rt-mcp.exe`).
With an API key: `$env:RT_API_KEY = '...'` in the same PowerShell before running it (written to the
settings file and the MCP registration; never echo it).

## Verify (any OS)

```bash
curl -s http://127.0.0.1:8765/health        # Windows PowerShell: curl.exe -s http://127.0.0.1:8765/health
```
Expect `"status": "ok"` and `pipeline.platform` = `mac` / `linux` / `windows`, `pipeline.gpu`
naming the GPU (or `profile: cpu`), and on Linux/Windows `pipeline.vendor`. Then a short test job
(any recording under the home folder) through MCP `transcribe_file` or `POST /jobs/from-path`.
`"pipeline": {"error": ...}` → the server runs but the pipeline environment is broken → re-run the
installer and read its output.

A newly registered MCP server appears in Claude Code only after a restart / new session.

## Update

```bash
cd "$RT" && git pull
scripts/install.sh --launchd          # macOS (restarts the LaunchAgent)
scripts/install-linux.sh --service    # Linux (restarts the systemd unit)
```
```powershell
cd C:\rt_transcriptor; git pull
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Service     # restarts the task
```
A restart marks a running job `failed` ("interrupted by server shutdown", or "… restart" after
an unclean stop): check `GET /health`
(`running`, `queued`) first. Versions are pinned (`pipeline/uv.lock`, `server/uv.lock`,
`MODEL_REVISIONS` / `WHISPER_CHECKPOINTS` / `GGUF_MODELS` in `pipeline/src/rt_pipeline/config.py`,
the llama.cpp tag + sha256 in the installers); `uv sync --locked` refuses to drift.

## Uninstall

Service and registration first, then (only if the user wants it) the data:
- macOS: `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server; rm ~/Library/LaunchAgents/com.rt-transcriptor.server.plist`
- Linux: `systemctl --user disable --now rt-transcriptor; rm ~/.config/systemd/user/rt-transcriptor.service; systemctl --user daemon-reload`
- Windows: `Unregister-ScheduledTask -TaskName rt-transcriptor -Confirm:$false` and delete
  `rt-transcriptor.lnk` from `shell:startup` if present
- all: `claude mcp remove --scope user rt-transcriptor`; remove the skill link
  (`~/.claude/skills/rt-transcriptor`, a symlink / junction — remove the link, not the repo).

Data (ask first, it holds the user's recordings and transcripts): jobs in
`~/.local/share/rt-transcriptor` (Windows `%LOCALAPPDATA%\rt-transcriptor`); models in
`~/.cache/huggingface` and `~/.cache/rt-transcriptor` (Windows: the same under `%USERPROFILE%`);
settings in `~/.config/rt-transcriptor` (Windows `%APPDATA%\rt-transcriptor`).
