# Operations: install, run, update, develop

| | macOS (Apple Silicon) | Linux x86_64 | Windows 10/11 x64 |
|---|---|---|---|
| Status | **validated** | **validated on AMD (ROCm)**; NVIDIA wired, not validated; CPU works (slow) | **not validated on hardware** (written and statically checked; jobs need `RT_EXPERIMENTAL_PLATFORM=1`) |
| Installer | `scripts/install.sh` (zsh) | `scripts/install-linux.sh` (bash) | `scripts\install-windows.ps1` (PowerShell 5.1 or 7) |
| Service | LaunchAgent `com.rt-transcriptor.server` | systemd user unit `rt-transcriptor.service` | scheduled task `rt-transcriptor` at logon (fallback: Startup-folder shortcut) |
| Speech models on | Apple GPU (MLX, MPS) | AMD (ROCm) / NVIDIA (CUDA) / CPU | NVIDIA (CUDA) / CPU (no torch-ROCm for Windows) |
| Local LLM on | Apple GPU (mlx-lm) | GPU via llama.cpp Vulkan build | GPU via llama.cpp CUDA build (NVIDIA) or Vulkan build |
| Disk (envs + models) | ~15 GB | ~35 GB (ROCm runtime ~18 GB) | ~25 GB |

All installers are idempotent (re-run after `git pull` or to repair), need no administrator
rights, and only *check* system prerequisites: they never install system packages.

## Prerequisites

Common to all platforms:
- **Hugging Face token** with access to the gated `pyannote/speaker-diarization-community-1`:
  create an account, accept the model's terms on its page, create a read token. Let the owner
  enter it with `uvx hf auth login` (stored in `~/.cache/huggingface/token`). Alternatives:
  `HF_TRANSCRIPTION_TOKEN` exported in `~/.zshrc` (macOS) or a `HF_TRANSCRIPTION_TOKEN=...` line in
  the settings file (Linux/Windows). Never put the token on a command line or in chat. Without it
  the installers warn, `--prefetch` refuses, and jobs fail with "No Hugging Face token" (unless the
  diarization is already cached).
- Network access for the first model download (Hugging Face; OpenAI CDN for the openai-whisper
  checkpoint on Linux/Windows; GitHub for llama.cpp; PyPI and download.pytorch.org for the
  environments).

macOS: Apple Silicon, `brew install uv ffmpeg`.

Linux (x86_64): `uv`, `ffmpeg` (with `libmp3lame` for the mp3 copy), `curl`, `sha256sum`, `tar`.
- AMD: the in-kernel `amdgpu` driver, `/dev/kfd`, and the user in the `render` and `video` groups
  (`sudo usermod -aG render,video $USER`, then log in again). No system ROCm: the ROCm runtime
  comes from pip with the `rocm` extra.
- NVIDIA: the proprietary driver (`nvidia-smi -L` works).
- Model mode: a Vulkan driver (mesa RADV on AMD; check `vulkaninfo --summary`).

Windows: 64-bit Windows 10 1809+ or 11; `winget install astral-sh.uv`, `winget install
Gyan.FFmpeg`, then a new terminal (`curl.exe` ships with Windows). NVIDIA: a current driver
(`nvidia-smi` works). Keep the repository in a short path (e.g. `C:\rt_transcriptor`) unless long
paths are enabled. Start the script with `powershell -ExecutionPolicy Bypass -File ...` (affects
only that run).

## Installers

| Purpose | macOS `install.sh` | Linux `install-linux.sh` | Windows `install-windows.ps1` |
|---|---|---|---|
| environments (always) | `uv sync --locked` (pipeline), `uv sync --locked --managed-python` (server) | `uv sync --locked --no-dev --extra <profile> --managed-python -p 3.13` (pipeline; no extra for `cpu`), server likewise without extra | same as Linux, extra `cuda` only on NVIDIA |
| download pinned speech models | `--prefetch` | `--prefetch` | `-Prefetch` |
| local LLM for model mode | `--llm` (implies `--prefetch`): Qwen3.5 9B MLX 4-bit | `--llm` (implies `--prefetch`): Qwen3.5 9B GGUF + llama.cpp `b13024` Vulkan build | `-Llm` (implies `-Prefetch`): GGUF + llama.cpp `b13024` CUDA 13.5 (+ cudart) or Vulkan build |
| service | `--launchd` | `--service` | `-Service` |
| link the skill into `~/.claude/skills/rt-transcriptor` | `--skill` (symlink) | `--skill` (symlink) | `-Skill` (directory junction) |
| register MCP in Claude Code (user scope, stdio `rt-mcp`) | `--mcp` | `--mcp` | `-Mcp` |
| GPU profile override | – | `--gpu rocm\|cuda\|cpu` | `-Gpu auto\|cuda\|cpu` |

Full setups:

```bash
scripts/install.sh --llm --skill --launchd --mcp                 # macOS
```
```bash
scripts/install-linux.sh --llm --service --skill --mcp           # Linux
```
```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Llm -Service -Skill -Mcp
```

With an API key in the installer's environment (`RT_API_KEY=… scripts/install.sh --launchd --mcp`;
Windows: `$env:RT_API_KEY = '…'` first), the key goes into the service configuration and into the
MCP registration (`-e RT_API_KEY=…`).

What each installer does, in order:

- **macOS**: checks `Darwin/arm64`, `uv`, `ffmpeg` → syncs both environments → token check →
  prefetch (`pyannote/speaker-diarization-community-1`, `mlx-community/whisper-large-v3-turbo`,
  `ihnatov-yuri/parakeet-tdt-0.6b-v3-uk`, + `mlx-community/Qwen3.5-9B-MLX-4bit` with `--llm`) at
  the pinned revisions → skill link → LaunchAgent (below) → MCP registration.
- **Linux**: checks `Linux/x86_64` and tools, warns if ffmpeg lacks libmp3lame → detects the
  profile (`/dev/kfd` + AMD vendor `0x1002` → `rocm`; working `nvidia-smi` → `cuda`; else `cpu`),
  checks the `render`/`video` groups, free disk → syncs → checks that torch sees the GPU (fails
  otherwise) → token check → prefetch (pyannote, Parakeet UK, the openai-whisper `turbo` checkpoint
  into `~/.cache/rt-transcriptor/whisper` after checking its URL digest, + the GGUF with `--llm`) →
  llama.cpp: downloads the pinned asset, checks its SHA-256, unpacks to
  `~/.cache/rt-transcriptor/llama.cpp/b13024/`, checks `ldd` and `--list-devices` → service →
  skill → MCP.
- **Windows**: checks 64-bit OS, build ≥ 17763, `uv`/`ffmpeg`/`curl.exe`, libmp3lame, long paths;
  detects NVIDIA (`Win32_VideoController` + `nvidia-smi -L`) → syncs → torch GPU check on `cuda` →
  token check → prefetch → llama.cpp (zip assets, SHA-256 checked) into
  `%USERPROFILE%\.cache\rt-transcriptor\llama.cpp\b13024\` → settings file and service →
  skill junction → MCP registration.

## Services

### macOS: LaunchAgent

`~/Library/LaunchAgents/com.rt-transcriptor.server.plist` (mode 600):
- `ProgramArguments`: `<repo>/server/.venv/bin/rt-server`; `WorkingDirectory`: home.
- `EnvironmentVariables`: `PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin`, `HF_HUB_OFFLINE=1`
  when all pinned speech models are cached, `RT_API_KEY` when given at install time.
- `RunAtLoad`, `KeepAlive` (restart after a crash), `ThrottleInterval` 30 s, `ExitTimeOut` 40 s
  (time for rt-server to stop the running pipeline), `NumberOfFiles` 4096.
- Log: `~/Library/Logs/rt-transcriptor.log` (stdout and stderr).
- The Hugging Face token is not in the plist: the pipeline finds it in the `hf auth login` file or
  via `zsh -ic` (`~/.zshrc`).

### Linux: systemd user unit

`~/.config/systemd/user/rt-transcriptor.service` (`$XDG_CONFIG_HOME/systemd/user/`):
```ini
[Service]
ExecStart=<repo>/server/.venv/bin/rt-server
WorkingDirectory=%h
EnvironmentFile=-<config folder>/env
Environment=XDG_CONFIG_HOME=<parent of the config folder>
Environment=PATH=/usr/local/bin:/usr/bin:/bin
# the next line is written only when the pinned speech models are cached
Environment=HF_HUB_OFFLINE=1
Restart=on-failure
RestartSec=30
TimeoutStopSec=40
MemoryHigh=15G
MemoryMax=16G
LimitNOFILE=4096
[Install]
WantedBy=default.target
```
`<config folder>` is `${XDG_CONFIG_HOME:-$HOME/.config}/rt-transcriptor`, resolved to an absolute
path when the installer runs; the unit also passes that `XDG_CONFIG_HOME` so the pipeline's token
lookup reads the same `env` file. The installer creates the file (folder 700, file 600) if missing
and writes `RT_API_KEY` when given. The unit runs while the user is logged in; to start it at boot the
owner runs once `sudo loginctl enable-linger $USER`. Logs: `journalctl --user -u rt-transcriptor`.

### Windows: scheduled task

- Task `rt-transcriptor`: action `server\.venv\Scripts\pythonw.exe -m rt_server.background`
  (no console window), trigger at logon of the installing user, `RunLevel Limited`, no execution
  time limit, restart up to 3× one minute apart, `MultipleInstances IgnoreNew`, starts on battery.
- If the task cannot be registered, a Startup-folder shortcut `rt-transcriptor.lnk` with the same
  command is created instead (no restart after a crash).
- Before (re)registering, the installer ends any running `rt_server.background` process (it holds
  port 8765) and stops the task.
- `rt_server.background` reads `%APPDATA%\rt-transcriptor\env` into the environment (variables
  already set win), logs to `%LOCALAPPDATA%\rt-transcriptor\server.log` (rotated to
  `server.log.1` above 10 MB) and starts the server.
- The installer manages these keys in the env file and keeps every other line:
  `RT_EXPERIMENTAL_PLATFORM=1`, `HF_HUB_DISABLE_SYMLINKS_WARNING=1`, `HF_HUB_OFFLINE=1` (or `0` when
  the models are not cached), and `RT_API_KEY` when given.

### Service control

| Action | macOS | Linux | Windows |
|---|---|---|---|
| status | `launchctl print gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user status rt-transcriptor` | `Get-ScheduledTask rt-transcriptor \| Get-ScheduledTaskInfo` |
| start | `launchctl kickstart gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user start rt-transcriptor` | `Start-ScheduledTask rt-transcriptor` |
| restart | `launchctl kickstart -k gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user restart rt-transcriptor` | `Stop-ScheduledTask rt-transcriptor; Start-ScheduledTask rt-transcriptor` |
| stop | `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user stop rt-transcriptor` | `Stop-ScheduledTask rt-transcriptor` |
| logs | `~/Library/Logs/rt-transcriptor.log` | `journalctl --user -u rt-transcriptor -n 100` | `%LOCALAPPDATA%\rt-transcriptor\server.log` |
| per-job log | `GET /jobs/{id}/log` or `<data>/jobs/<id>/pipeline.log` | same | same |

Stopping or restarting the service ends a running job (`failed`, "interrupted by server shutdown"
or, after an unclean stop, "interrupted by server restart"); see
[workflows.md → Server restart](workflows.md#4-server-restart).

## Settings

| | macOS | Linux | Windows |
|---|---|---|---|
| Where the server's settings live | plist `EnvironmentVariables` | `~/.config/rt-transcriptor/env` (`$XDG_CONFIG_HOME/rt-transcriptor/env` at install time) via systemd `EnvironmentFile` | `%APPDATA%\rt-transcriptor\env`, read by `rt_server.background` |
| Format | plist XML | `KEY=VALUE` lines, `#` comments | `KEY=VALUE` lines, `#` comments |
| Apply a change | re-run `install.sh --launchd` (or edit, then bootout + bootstrap) | `systemctl --user restart rt-transcriptor` | restart the task |
| Token lookup in the env file | no (zsh / hf file) | yes | yes |

Note: on Linux, only systemd reads the env file into the server's environment; a manual
`rt-server` start does not (the pipeline still reads the token from it). On Windows, a manual
`python -m rt_server.background` reads it; plain `rt-server` does not.

Server variables (`RT_HOST`, `RT_PORT`, `RT_DATA_DIR`, `RT_API_KEY`, `RT_ALLOWED_DIRS`,
`RT_ALLOWED_HOSTS`, `RT_JOB_TIMEOUT`, `RT_TRANSCRIBE_CMD`, `RT_APPLY_CMD`, `RT_SERVER_URL`) and
pipeline variables (`HF_*`, `RT_CACHE_DIR`, `RT_WORD_CONFIDENCE`, `RT_EXPERIMENTAL_PLATFORM`,
`RT_GPU_PROFILE`, `RT_LLAMA_SERVER`, `RT_ALLOW_UNPINNED`, `RT_PLATFORM`) are listed in
[interfaces.md → Environment variables](interfaces.md#environment-variables). The pipeline
inherits the server's environment, so both kinds go into the same place.

## Data, models and caches

| What | macOS / Linux | Windows |
|---|---|---|
| Job database `jobs.sqlite`, job folders `jobs/<id>/{input/, out/, pipeline.log}` | `~/.local/share/rt-transcriptor/` (`RT_DATA_DIR`) | `%LOCALAPPDATA%\rt-transcriptor\` (also `server.log`) |
| Settings file | `~/.config/rt-transcriptor/env` (Linux) | `%APPDATA%\rt-transcriptor\env` |
| Hugging Face models and token | `~/.cache/huggingface/` (`HF_HOME`) | `%USERPROFILE%\.cache\huggingface\` |
| Diarization cache, openai-whisper checkpoint, llama.cpp build | `~/.cache/rt-transcriptor/{diar,whisper,llama.cpp}/` (`RT_CACHE_DIR`) | `%USERPROFILE%\.cache\rt-transcriptor\…` |
| Service logs | macOS `~/Library/Logs/rt-transcriptor.log`; Linux journal | `server.log` above |

Job folders keep the audio copy (mp3), uploads, transcripts and logs until
`DELETE /jobs/{id}?purge=true`. Nothing is cleaned up automatically.

## Verify

```bash
curl -s http://127.0.0.1:8765/health
```
(Windows PowerShell: `curl.exe -s http://127.0.0.1:8765/health`.) Expect `"status": "ok"`,
`pipeline.platform` = `mac` / `linux` / `windows`, `pipeline.implemented` (false on Windows),
`pipeline.gpu` naming the GPU (or `profile: cpu`), and `auth` matching your key setting. Then run a
short job on any recording under the home folder:

```bash
curl -s -X POST http://127.0.0.1:8765/jobs/from-path -H 'content-type: application/json' \
  -d '{"path": "/Users/me/Desktop/sample.m4a", "options": {"speakers": 2}}'
```

and poll `GET /jobs/<id>` until `done`. A newly registered MCP server appears in Claude Code
after a restart or in a new session (`claude mcp list` shows it).

## Update

```bash
git pull
scripts/install.sh --launchd            # macOS: re-syncs and reloads the LaunchAgent
```
```bash
scripts/install-linux.sh --service      # Linux: re-syncs and restarts the unit
```
```powershell
git pull; powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Service
```
Add `--prefetch` / `--llm` (`-Prefetch` / `-Llm`) when a model pin or the llama.cpp tag changed,
so the service keeps running offline. A restart ends a running job: check `GET /health`
(`running`, `queued`) first. `uv sync --locked` refuses an environment that does not match the
lock. Upgrading pins themselves: [architecture.md → Upgrading a pin safely](architecture.md#upgrading-a-pin-safely).

## Uninstall

Service and registrations first:
- macOS: `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server; rm ~/Library/LaunchAgents/com.rt-transcriptor.server.plist`
- Linux: `systemctl --user disable --now rt-transcriptor; rm ~/.config/systemd/user/rt-transcriptor.service; systemctl --user daemon-reload`
- Windows: `Unregister-ScheduledTask -TaskName rt-transcriptor -Confirm:$false`, and delete
  `rt-transcriptor.lnk` from `shell:startup` if present.
- All: `claude mcp remove --scope user rt-transcriptor`; remove the link
  `~/.claude/skills/rt-transcriptor` (a symlink or junction: remove the link, not its target).

Then, only if wanted (the job folders hold recordings and transcripts): the data folder, the
caches (`~/.cache/rt-transcriptor`, the pinned repos in `~/.cache/huggingface`), the settings
folder, and the repository with its `.venv` folders.

## Running parts by hand (development)

### Pipeline alone

```bash
cd pipeline
.venv/bin/rt-transcribe --platform-info                     # platform, backends, GPU, pins
.venv/bin/rt-transcribe ~/Desktop/call.mov -o /tmp/call_out --speakers 2
.venv/bin/rt-transcribe ~/Desktop/call.mov -o /tmp/call_out --mode model --debug
.venv/bin/rt-apply-edits /tmp/call_out my_edits.json
.venv/bin/rt-local-edit /tmp/call_out --model qwen3.5-9b     # model-mode post-edit on an existing folder
```
Windows: `pipeline\.venv\Scripts\rt-transcribe.exe …` with `RT_EXPERIMENTAL_PLATFORM=1` set in
the shell. Use the venv's executables directly; on Linux never `uv run` without the GPU extra.
The CLI needs no server; its output folder is the same as a job's `out/`.

### Server alone

```bash
cd server
RT_DATA_DIR=/tmp/rt-dev RT_PORT=8766 .venv/bin/rt-server           # separate data and port
.venv/bin/rt-server --no-mcp                                       # without /mcp/
```
Point it at another pipeline with `RT_TRANSCRIBE_CMD` / `RT_APPLY_CMD` (the server tests use a
stub script this way). Do not run a second server on 8765 while the service is installed.

### MCP

```bash
claude mcp add --scope user rt-transcriptor -- "$PWD/server/.venv/bin/rt-mcp"              # stdio
claude mcp add --transport http rt-transcriptor http://127.0.0.1:8765/mcp/                # HTTP
RT_SERVER_URL=http://127.0.0.1:8766 server/.venv/bin/rt-mcp                                # stdio against a dev server
```
With a key: `-e RT_API_KEY=…` for stdio, `--header "Authorization: Bearer …"` for HTTP.

## Tests

Both suites are offline unit tests (no models, no network, no GPU): the pipeline tests use a fake
`whisper` module and a fake `llama-server` (`tests/fake_llama_server.py`); the server tests use a
temporary `RT_DATA_DIR` and a stub pipeline.

```bash
cd pipeline && uv run --locked pytest        # macOS
cd server && uv run --locked pytest          # any OS
```

Linux and Windows pipeline: the installers sync with `--no-dev` (no pytest) and the GPU extra.
Sync the dev group *with the same extra*, then run the venv's interpreter:

```bash
cd pipeline && uv sync --locked --extra rocm && .venv/bin/python -m pytest      # or --extra cuda; no extra for CPU
```

Coverage: confidence grouping and the transcript-unchanged guarantee; the Hybrid router (in-process
and child routes, failure fallback); `LlamaCppLLM` against the fake server (template, greedy
stream, early stop, shutdown, crash); platform detection and profiles (mac-only and
Windows-simulated cases); `TorchWhisper` fields and the checkpoint pin; server settings and
`pipeline_argv`, env-file parsing and the background launcher, the Windows Job Object structure
layout, POSIX process-group kill, and a real `Worker` cancelling a stub pipeline tree. Some tests
are skipped on platforms they do not apply to.

The quality gate for model or dependency changes is the eval set, not these tests
([architecture.md → Upgrading a pin safely](architecture.md#upgrading-a-pin-safely)).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `curl: connection refused` on :8765 | service not running → start it (table above); still failing → read the service log |
| `/health` → `"pipeline": {"error": ...}` | pipeline environment missing or broken → re-run the installer. An error is retried after 30 s (a success stays cached), so no restart is needed |
| job `failed`: `No Hugging Face token` | token not found → [Prerequisites](#prerequisites); for the Linux/Windows file, restart the service after adding it |
| job `failed`: `... not validated yet ... RT_EXPERIMENTAL_PLATFORM` | Windows without the flag → re-run `install-windows.ps1 -Service` (writes it to the env file) |
| job `failed`: `--model X is not a known/pinned model` / `--llm X ...` | an option names an unpinned model → use a listed alias (`/health` → `pipeline.asr_backends`, `llms`) |
| job `failed`: `No audio track in X` / `ffmpeg could not read X` / `the audio track is empty` | not a readable recording |
| job `failed`: `interrupted by server restart` / `interrupted by server shutdown` / `timeout after Ns` | resubmit with `POST /jobs/{id}/rerun`; raise `RT_JOB_TIMEOUT` for very long files |
| job `failed`: `diarize worker failed (exit N)` | see `GET /jobs/{id}/log`; GPU problems retry on CPU automatically; persistent → check memory, the token's access to the pyannote model, `HF_HUB_OFFLINE` with an uncached model |
| HTTP 401 | `RT_API_KEY` is set: send `Authorization: Bearer …`; for `rt-mcp` re-register with `-e RT_API_KEY=…` |
| HTTP 403 `path outside RT_ALLOWED_DIRS` | add the folder to `RT_ALLOWED_DIRS` (path-separated) and restart, or upload with `POST /jobs` |
| HTTP 403 `cross-origin request refused` / 421 `Host not allowed` | a browser page or a non-loopback Host name → use 127.0.0.1, or add the name to `RT_ALLOWED_HOSTS` |
| HTTP 409 `job is running` / `job is queued` | wait (`wait_for_job`) before reading results, editing or rerunning |
| HTTP 409 `job is still stopping, retry` | purge of a job whose pipeline has not exited yet → retry after a few seconds |
| HTTP 422 on `/edits` | an index not in the raw transcript, an unknown key or a bad `lang`; nothing was applied |
| model mode: `result.local_edit_failed: true` | job log: Linux/Windows → llama.cpp missing (installer `--llm` / `-Llm`) or GPU driver (Vulkan / CUDA); macOS → LLM not cached with `HF_HUB_OFFLINE=1` (`install.sh --llm`). The raw transcript is still delivered |
| Linux log: `a GPU is present but torch ... cannot use it` | a plain `uv sync` / `uv run` replaced the GPU torch build → re-run `install-linux.sh` |
| Linux: works only while logged in | `sudo loginctl enable-linger $USER` (owner) |
| very slow | `pipeline.gpu.profile` is `cpu` (Windows without NVIDIA, no GPU access, missing `render`/`video` groups) |
| first job very slow / fails offline | models not prefetched → installer `--prefetch` (the service runs with `HF_HUB_OFFLINE=1` only when everything is cached) |
| wrong languages in a mixed recording | check `debug_segments.json` (`debug` option) for language probabilities; force `lang` or restrict `langs`; give `speakers` |
| speakers split or merged wrongly | give `speakers` (or `min_speakers` / `max_speakers`); these are part of the diarization cache key, so a rerun with them diarizes again. To force a fresh diarization otherwise, delete `~/.cache/rt-transcriptor/diar/` |
| Windows: a console window flashes, or Cyrillic shows as `?` in logs | not expected (the service is windowless and UTF-8): collect `server.log` and the job's `pipeline.log` and report it |
