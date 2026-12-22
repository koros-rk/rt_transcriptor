# Operations: install, run, update, develop

| | macOS (Apple Silicon) | Linux x86_64, native | Linux x86_64, Docker |
|---|---|---|---|
| Status | **validated** | **validated on AMD (ROCm)**; NVIDIA: headless validated (L4, A10), model mode not; CPU works (slow) | AMD image (`GPU=rocm`) is the validated stack in a container; `cuda` wired, not validated; `cpu` works (slow) |
| Installer | `scripts/install.sh` (zsh) | `scripts/install-linux.sh` (bash) | `docker/compose.yaml` + `docker/Dockerfile` ([Docker](#linux-docker)) |
| Service | LaunchAgent `com.rt-transcriptor.server` | systemd user unit `rt-transcriptor.service` | container `rt-transcriptor` (`restart: unless-stopped`) |
| Speech models on | Apple GPU (MLX, MPS) | AMD (ROCm) / NVIDIA (CUDA) / CPU | AMD (ROCm) / NVIDIA (CUDA) / CPU |
| Local LLM on | Apple GPU (mlx-lm) | GPU via llama.cpp Vulkan build | GPU via llama.cpp built in the image (HIP for the `GFX` target / CUDA / CPU) |
| Disk (envs + models) | ~15 GB | ~35 GB (ROCm runtime ~18 GB) | image ~12 GB (one GPU target), models ~12 GB, build cache much more while building |

**Not supported:** Windows (natively and through Docker Desktop / WSL2: WSL2 has no `/dev/kfd`;
the GPU appears as `/dev/dxg`, which this project does not handle), Intel Macs, and macOS in
Docker (MLX needs the native install).

The native installers are idempotent (re-run after `git pull` or to repair), need no administrator
rights, and only *check* system prerequisites: they never install system packages.

## Prerequisites

Common to all platforms:
- **Hugging Face token** with access to the gated `pyannote/speaker-diarization-community-1`:
  create an account, accept the model's terms on its page, create a read token. Let the owner
  enter it with `uvx hf auth login` (stored in `~/.cache/huggingface/token`). Alternatives:
  `HF_TRANSCRIPTION_TOKEN` exported in `~/.zshrc` (macOS), a `HF_TRANSCRIPTION_TOKEN=...` line in
  the settings file (Linux), or for Docker `hf auth login` inside the container (stored on the
  `/models` volume) or the variable in `docker/.env`. Never put the token on a command line or in chat. Without it
  the installers warn, `--prefetch` refuses, and jobs fail with "No Hugging Face token" (unless the model is
  already cached and the service runs with `HF_HUB_OFFLINE=1`, e.g. copied from another machine, or the
  diarization is already cached).
- Network access for the first model download (Hugging Face; OpenAI CDN for the openai-whisper
  checkpoint on Linux; GitHub for llama.cpp; PyPI and download.pytorch.org for the
  environments).

macOS: Apple Silicon, `brew install uv ffmpeg`.

Linux (x86_64): `uv`, `ffmpeg` (with `libmp3lame` for the mp3 copy), `curl`, `sha256sum`, `tar`.
- AMD: the in-kernel `amdgpu` driver, `/dev/kfd`, and the user in the `render` and `video` groups
  (`sudo usermod -aG render,video $USER`, then log in again). No system ROCm: the ROCm runtime
  comes from pip with the `rocm` extra.
- NVIDIA: the proprietary driver (`nvidia-smi -L` works).
- Model mode: a Vulkan driver (mesa RADV on AMD; check `vulkaninfo --summary`).

Docker (Linux host): Docker Engine with Compose v2.24+ (the override files use `!reset`). AMD:
the `amdgpu` driver and `/dev/kfd` on the host (nothing else: ROCm is inside the image). NVIDIA:
the driver and the NVIDIA Container Toolkit.

## Installers

| Purpose | macOS `install.sh` | Linux `install-linux.sh` |
|---|---|---|
| environments (always) | `uv sync --locked` (pipeline), `uv sync --locked --managed-python` (server) | `uv sync --locked --no-dev --extra <profile> --managed-python -p 3.13` (pipeline; no extra for `cpu`), server likewise without extra |
| download pinned speech models (`rt-prefetch`) | `--prefetch` | `--prefetch` |
| local LLM for model mode (`rt-prefetch --llm`) | `--llm` (implies `--prefetch`): Qwen3.5 9B MLX 4-bit | `--llm` (implies `--prefetch`): Qwen3.5 9B GGUF + llama.cpp `b13024` Vulkan build |
| service | `--launchd` | `--service` |
| link the skill into `~/.claude/skills/rt-transcriptor` | `--skill` (symlink) | `--skill` (symlink) |
| remove an old `rt-transcriptor` MCP registration from Claude Code (there is no local MCP any more) | `--mcp` | `--mcp` |
| GPU profile override | – | `--gpu rocm\|cuda\|cpu` |

The model download is the pipeline's console script `rt-prefetch [--llm]` (needs the token);
`rt-prefetch --check` only checks the cache, offline, and decides whether the service runs with
`HF_HUB_OFFLINE=1`. The Docker image uses the same script.

Full setups:

```bash
scripts/install.sh --llm --skill --launchd                       # macOS
```
```bash
scripts/install-linux.sh --llm --service --skill                 # Linux
```

With an API key in the installer's environment (`RT_API_KEY=… scripts/install.sh --launchd`), the key goes into the service configuration.

What each installer does, in order:

- **macOS**: checks `Darwin/arm64`, `uv`, `ffmpeg` → syncs both environments → token check →
  prefetch (`pyannote/speaker-diarization-community-1`, `mlx-community/whisper-large-v3-turbo`,
  `ihnatov-yuri/parakeet-tdt-0.6b-v3-uk`, + `mlx-community/Qwen3.5-9B-MLX-4bit` with `--llm`) at
  the pinned revisions → skill link → LaunchAgent (below).
- **Linux**: checks `Linux/x86_64` and tools, warns if ffmpeg lacks libmp3lame → detects the
  profile (`/dev/kfd` + AMD vendor `0x1002` → `rocm`; working `nvidia-smi` → `cuda`; else `cpu`),
  checks the `render`/`video` groups, free disk → syncs → checks that torch sees the GPU (fails
  otherwise) → token check → prefetch (pyannote, Parakeet UK, GigaAM-v4, the openai-whisper `turbo` checkpoint
  into `~/.cache/rt-transcriptor/whisper` after checking its URL digest, + the GGUF with `--llm`) →
  llama.cpp: downloads the pinned asset, checks its SHA-256, unpacks to
  `~/.cache/rt-transcriptor/llama.cpp/b13024/`, checks `ldd` and `--list-devices` → service →
  skill.

## Linux: Docker

A Linux container with the same pipeline, server and llama.cpp, for Linux hosts. Supported: AMD
(`GPU=rocm`, the validated stack) and CPU; NVIDIA (`GPU=cuda`) is wired, not validated. Not
supported: Docker Desktop on Windows / WSL2, and macOS (MLX does not run in a container).

Files: `docker/Dockerfile` (Ubuntu 24.04; build args `GPU=rocm|cuda|cpu`, `GFX`),
`docker/compose.yaml` (service `rt`, container `rt-transcriptor`, AMD devices),
`docker/compose.nvidia.yaml` / `docker/compose.cpu.yaml` (overrides), `docker/env.example`.

```bash
cp docker/env.example docker/.env        # set RT_UID/RT_GID, RT_VIDEO_GID/RT_RENDER_GID, RT_GFX, the three folders
mkdir -p ~/.cache/rt-transcriptor-docker/models ~/.local/share/rt-transcriptor-docker ~/rt-work   # the folders from .env
```
```bash
docker compose -f docker/compose.yaml build
```
```bash
docker compose -f docker/compose.yaml run --rm rt hf auth login           # token into /models/hf/token
```
```bash
docker compose -f docker/compose.yaml run --rm rt rt-prefetch --llm       # ~11 GB into /models
```
```bash
docker compose -f docker/compose.yaml up -d
```
NVIDIA / CPU: add `-f docker/compose.nvidia.yaml` / `-f docker/compose.cpu.yaml` to every command.

The image:
- syncs the pipeline from the repo lock with the matching extra (`uv sync --locked --extra rocm`)
  and, in the same layer, removes the ROCm kernels of every GPU family except `GFX` (`rocminfo |
  grep -m1 gfx` on the host; default `gfx1101`): ~12 GB instead of ~18 GB;
- builds llama.cpp at the pinned tag `b13024` in a separate stage: HIP for `GFX` against
  `rocm-sdk-devel` 7.14.1 (the ROCm release of the pinned torch), CUDA for `cuda`, plain CPU for
  `cpu`; only the binary is copied (`RT_LLAMA_SERVER=/opt/llama/llama-server`, a wrapper that adds
  the venv's GPU libraries for that process only);
- installs `ffmpeg`, `socat` and the libraries the pip ROCm runtime needs (`libatomic1 libnuma1
  libelf1t64 libdrm2 libdrm-amdgpu1 libgomp1`) plus `libc6-dev`, without which MIOpen cannot
  compile its kernels and diarization silently falls back to the CPU.

Runtime:
- **Port:** `rt-server` listens on 127.0.0.1:8765 *inside* the container (no `RT_API_KEY`
  needed, server checks unchanged); `socat` forwards container port 8766 to it, and compose
  publishes that **only on the host loopback** `127.0.0.1:8765`. Nothing is reachable from the
  network.
- **Volumes:** `/models` (HF cache, token, Whisper checkpoint, GGUF, diarization cache), `/data`
  (`RT_DATA_DIR`: jobs DB, job folders), `/work` (`RT_ALLOWED_DIRS`: the only folder jobs may read).
  The container runs as `RT_UID:RT_GID`, which must own the three host folders.
- **GPU:** AMD passes `/dev/kfd` and `/dev/dri` and adds the host's `video` and `render` group ids
  (`RT_VIDEO_GID`, `RT_RENDER_GID`: numbers, since names differ between distributions). NVIDIA uses
  `gpus: all`. The entry point warns when `/dev/kfd` is not accessible.
- **Offline:** at start, `rt-prefetch --check` decides `HF_HUB_OFFLINE=1`, as the native services do.
- **Clients:** the HTTP API at `http://127.0.0.1:8765` (no MCP in the local container). Files are referenced by their path
  **inside the container** (`/work/...`); `RT_PATH_MAP` (e.g. `/home/me/rt-work=/work`) lets the
  server translate host paths.
- **CLI in the container:** `docker compose -f docker/compose.yaml run --rm rt rt-transcribe /work/call.m4a -o /work/call_out`.

## Public access (browser recorder)

The recorder extension, a Telegram bot or a web front reach the server over the internet. Only
the public API (`/auth/*`, `/me`, `/recordings*`, see
[interfaces.md → Public API](interfaces.md#public-api-recorder-extension-bot-front)) is exposed,
through Caddy with automatic TLS; rt-server stays on `127.0.0.1`.

1. **DNS:** an A/AAAA record for your name (e.g. `rt.example.com`) → this machine; ports 80 and 443
   reachable from the internet (router port forwarding if needed).
2. **Server settings** (service env / `docker/.env`): `RT_ALLOWED_HOSTS=rt.example.com`,
   optionally `RT_NOTIFY_URL` + `RT_NOTIFY_SECRET` (webhooks), `RT_RETENTION_DAYS` (default 14).
   Keep `RT_HOST=127.0.0.1`. Also set `RT_API_KEY`: rt-server tells public requests from local
   ones by the proxy's headers, and with a key a misconfigured proxy still does not open the admin
   routes (local scripts and the skill then need the key too). Restart the service.
   Retention also deletes jobs made through the skill: copy transcripts you want to keep,
   or set `RT_RETENTION_DAYS=0`.
3. **Users:** `rt-server users add NAME` (password asked interactively; ≥ 12 characters). In
   Docker: `docker exec -it rt-transcriptor rt-server users add NAME`. If the service has its own
   `RT_DATA_DIR`, run the command with the same value, otherwise the user lands in another database.
4. **Caddy:** install it from the distribution (`pacman -S caddy`, `apt install caddy`), copy
   [deploy/caddy/Caddyfile](../deploy/caddy/Caddyfile) to `/etc/caddy/Caddyfile`, replace the
   domain, check it with `caddy validate --config /etc/caddy/Caddyfile`, `sudo systemctl enable --now caddy`. Caddy gets the certificate by itself.
5. **Firewall:** allow only 80/443 from outside (`ufw allow 80,443/tcp` or
   `firewall-cmd --add-service=http --add-service=https --permanent`); 8765 is loopback-only
   anyway.
6. **Check from outside** (another network):
   - `https://rt.example.com/jobs` and `/docs` → `404`; `/me` without a token → `401`;
   - six wrong passwords for one user → `429` on the sixth, the right one still `429` for 15 min
     (`rt-server users enable NAME` lifts the lock). Somebody who knows a user name can keep it
     locked on purpose (at most 4 h at a time); browsers that are logged in keep working;
   - `nmap -p- rt.example.com` shows only 80 and 443.

What protects it: TLS; only public routes forwarded; the admin key never works through the
proxy; scrypt passwords with per-user lockout and per-IP limits; 30-min access tokens with
rotating refresh tokens; per-user ownership of recordings (another user's id → `404`); body and
recording size limits; uploads are opened as WebM only; data deleted after 14 days. Optional: fail2ban on the Caddy log
(`/var/log/caddy/rt-access.log`, status 401/429 on `/auth/login`), or Caddy's rate-limit plugin.

## Hosted: Railway + Modal

rt-server on a small host without a GPU, transcription on Modal. Design and reasons:
[design/modal-backend.md](design/modal-backend.md) (Ukrainian). **The audio leaves your machines:** it
is stored in the US on a Modal volume while it is processed and deleted right after.

1. **Modal, from a machine with the models** (`rt-prefetch` done, logged in with `modal setup`):
   ```bash
   uv run --project remote modal environment create rt
   uv run --project remote modal run --env rt deploy/modal/app.py
   uv run --project remote modal deploy --env rt deploy/modal/app.py
   ```
   Repeat the last line after a change in `pipeline/` or `remote/src/rt_remote/runner.py` (it takes the
   **committed** files). Set a spend limit in Modal's *Usage & Billing*.
2. **Credentials for the server only:** a service user that sees nothing but the environment `rt`.
   ```bash
   uv run --project remote modal workspace service-users create rt-server
   uv run --project remote modal workspace service-users set-role rt-server rt contributor
   ```
3. **Password hash** of the first user: `server/.venv/bin/rt-server users hash`.
4. **Railway:** a service from this GitHub repository with
   - a volume at `/data` (users, recordings, transcripts), one replica, draining time 30 s;
   - health check `/health`; a public domain;
   - variables: `RAILWAY_DOCKERFILE_PATH=docker/Dockerfile.cloud`, `MODAL_ENVIRONMENT=rt`,
     `RT_CLIENT_IP_HEADER=x-real-ip`, `RT_RETENTION_DAYS=14`, and the secrets `MODAL_TOKEN_ID`,
     `MODAL_TOKEN_SECRET`, `RT_INIT_USER`, `RT_INIT_PASSWORD_HASH`.
5. In the recorder extension set the server address to `https://<name>.up.railway.app`.

From outside only `/auth/*`, `/me`, `/recordings*`, a bare `/health` and (with `RT_PUBLIC_URL`, below)
`/mcp/` with the OAuth routes and `/uploads/` answer. `/jobs` and `/docs` work only inside the container
(`railway ssh`; the key is in `/data/api_key`). A deploy restarts the
service for a moment: the extension keeps its packets and sends them again, and a job on Modal goes
on and is picked up after the start.

### Agents (MCP)

People connect their own agent (Claude Code, claude.ai, other MCP clients) with the account they got
from the bot; the agent then works with their recordings only. Design:
[design/mcp.md](design/mcp.md); interface: [interfaces.md](interfaces.md#mcp-tools).

- **On:** `RT_PUBLIC_URL=https://<name>.up.railway.app` on `rt-server` (restart). Unset = no `/mcp/`.
  Check: `curl -s https://<name>.up.railway.app/.well-known/oauth-authorization-server` names the
  endpoints; `POST /mcp/` without a login answers 401 with `resource_metadata`.
- **Claude Code:** `claude mcp add --transport http rt-transcriptor https://<name>.up.railway.app/mcp/`,
  then `/mcp` in Claude Code → authenticate: the browser opens the server's login page, the person
  types the email and password from the bot and allows access.
- **claude.ai:** Settings → Connectors → add a custom connector with the same `/mcp/` address; the
  same login page follows.
- **The bot:** «Акаунт → Підключені агенти» lists the agents (client, connected, last used) and
  disconnects one or all. A new password disconnects all of them.
- Recordings have short codes (`K7Q2MX`) in the bot; the person gives one to the agent, the agent
  finds the recording by it. Files the agent uploads go through a one-time address (200 MB, 15 min).

### Telegram bot

A second service of the same Railway project, from the same repository. Design:
[design/telegram-bot.md](design/telegram-bot.md) (Ukrainian). No domain, no volume, **one replica**, no
overlap of deployments (two pollers would take messages from each other).

| Service | Variable | Value |
|---|---|---|
| `rt-server` | `RT_BOT_KEY` | long random value, `openssl rand -hex 32`; without it `/bot/*` does not exist |
| | `RT_BOT_ADMINS` | Telegram ids of the owner(s), comma-separated; the bot answers `/id` |
| | `RT_EDITORS`, `ANTHROPIC_API_KEY`, `RT_EDITOR_MONTHLY_USD` | optional: `haiku`, the key, a monthly limit: the text is edited by Claude before anybody gets it ([design](design/transcript-editor.md)). The bot then says so on its first screen, in `/help` and in the account |
| | `RT_QUOTA_HOURS` | `20`: hours of audio per person and month (`0` = no limit; owners have none) |
| | `RT_DEFAULT_TERMS` or `RT_DEFAULT_TERMS_FILE` | optional: the owner's domain terms for every recording and job without its own list ([terms file](interfaces.md#terms-file)): the text, or a file on the volume such as `/data/terms.txt`. Private: set it in Railway only, never in the repository |
| `rt-bot` | `RAILWAY_DOCKERFILE_PATH` | `docker/Dockerfile.bot` |
| | `TG_BOT_TOKEN` | from @BotFather |
| | `RT_BOT_KEY` | `${{rt-server.RT_BOT_KEY}}` |
| | `RT_SERVER_URL` | `http://${{rt-server.RAILWAY_PRIVATE_DOMAIN}}:8080` |
| | `RT_PUBLIC_URL` | `https://<name>.up.railway.app`: shown by the bot with the extension: people type it once (Chrome installs from the Chrome Web Store, Firefox from the signed `.xpi` in `recorder/release/`) |

Tests (real server in the process, fake Telegram): `cd bot && uv run --with-editable ../server pytest`.

The same switch works on any machine: `cd remote && uv sync`, then `RT_PIPELINE=modal` for rt-server.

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

### Service control

| Action | macOS | Linux | Docker (`dc` = `docker compose -f docker/compose.yaml`) |
|---|---|---|---|
| status | `launchctl print gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user status rt-transcriptor` | `dc ps` |
| start | `launchctl kickstart gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user start rt-transcriptor` | `dc up -d` |
| restart | `launchctl kickstart -k gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user restart rt-transcriptor` | `dc restart` |
| stop | `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user stop rt-transcriptor` | `dc stop` |
| logs | `~/Library/Logs/rt-transcriptor.log` | `journalctl --user -u rt-transcriptor -n 100` | `dc logs --tail 100` |
| per-job log | `GET /jobs/{id}/log` or `<data>/jobs/<id>/pipeline.log` | same | same (`<data>` = the `/data` volume) |

Stopping or restarting the service ends a running job (`failed`, "interrupted by server shutdown"
or, after an unclean stop, "interrupted by server restart"); see
[workflows.md → Server restart](workflows.md#4-server-restart).

## Settings

| | macOS | Linux | Docker |
|---|---|---|---|
| Where the server's settings live | plist `EnvironmentVariables` | `~/.config/rt-transcriptor/env` (`$XDG_CONFIG_HOME/rt-transcriptor/env` at install time) via systemd `EnvironmentFile` | `docker/.env` (compose variables) → `environment:` of the service |
| Format | plist XML | `KEY=VALUE` lines, `#` comments | `KEY=VALUE` lines, `#` comments |
| Apply a change | re-run `install.sh --launchd` (or edit, then bootout + bootstrap) | `systemctl --user restart rt-transcriptor` | `dc up -d` (recreates the container) |
| Token lookup in the env file | no (zsh / hf file) | yes | `HF_TRANSCRIPTION_TOKEN` in `docker/.env`, or `hf auth login` in the container |

Note: on Linux, only systemd reads the env file into the server's environment; a manual
`rt-server` start does not (the pipeline still reads the token from it).

Server variables (`RT_HOST`, `RT_PORT`, `RT_DATA_DIR`, `RT_API_KEY`, `RT_ALLOWED_DIRS`,
`RT_ALLOWED_HOSTS`, `RT_JOB_TIMEOUT`, `RT_TRANSCRIBE_CMD`, `RT_APPLY_CMD`, `RT_PUBLIC_URL`) and
pipeline variables (`HF_*`, `RT_CACHE_DIR`, `RT_WORD_CONFIDENCE`,
`RT_GPU_PROFILE`, `RT_LLAMA_SERVER`, `RT_ALLOW_UNPINNED`, `RT_PLATFORM`) are listed in
[interfaces.md → Environment variables](interfaces.md#environment-variables). The pipeline
inherits the server's environment, so both kinds go into the same place.

## Data, models and caches

| What | macOS / Linux native | Docker (container path → host folder from `docker/.env`) |
|---|---|---|
| Job database `jobs.sqlite`, job folders `jobs/<id>/{input/, out/, pipeline.log}` | `~/.local/share/rt-transcriptor/` (`RT_DATA_DIR`) | `/data` → `RT_DATA_DIR_HOST` |
| Settings file | `~/.config/rt-transcriptor/env` (Linux) | `docker/.env` (container: `/data/config`) |
| Hugging Face models and token | `~/.cache/huggingface/` (`HF_HOME`) | `/models/hf` → `RT_MODELS_DIR` |
| Diarization cache, openai-whisper checkpoint, llama.cpp build | `~/.cache/rt-transcriptor/{diar,whisper,llama.cpp}/` (`RT_CACHE_DIR`) | `/models/rt-cache` (llama.cpp is inside the image: `/opt/llama`) |
| Recordings jobs may read (`RT_ALLOWED_DIRS`) | home folder (default) | `/work` → `RT_WORK_DIR` only |
| Service logs | macOS `~/Library/Logs/rt-transcriptor.log`; Linux journal | `docker compose logs` |

Job folders keep the audio copy (mp3), uploads, transcripts and logs until
`DELETE /jobs/{id}?purge=true`. Nothing is cleaned up automatically.

## Verify

```bash
curl -s http://127.0.0.1:8765/health
```
Expect `"status": "ok"`, `pipeline.platform` = `mac` / `linux`, `pipeline.implemented: true`,
`pipeline.gpu` naming the GPU (or `profile: cpu`), and `auth` matching your key setting. Then run a
short job on any recording under the home folder:

```bash
curl -s -X POST http://127.0.0.1:8765/jobs/from-path -H 'content-type: application/json' \
  -d '{"path": "/Users/me/Desktop/sample.m4a", "options": {"speakers": 2}}'
```

and poll `GET /jobs/<id>` until `done`.

## Update

```bash
git pull
scripts/install.sh --launchd            # macOS: re-syncs and reloads the LaunchAgent
```
```bash
scripts/install-linux.sh --service      # Linux: re-syncs and restarts the unit
```
```bash
git pull && docker compose -f docker/compose.yaml build && docker compose -f docker/compose.yaml up -d   # Docker
```
Add `--prefetch` / `--llm` (Docker: `rt-prefetch [--llm]` in the container) when a model pin or the llama.cpp tag changed,
so the service keeps running offline. A restart ends a running job: check `GET /health`
(`running`, `queued`) first. `uv sync --locked` refuses an environment that does not match the
lock. Upgrading pins themselves: [architecture.md → Upgrading a pin safely](architecture.md#upgrading-a-pin-safely).

## Uninstall

Service and registrations first:
- macOS: `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server; rm ~/Library/LaunchAgents/com.rt-transcriptor.server.plist`
- Linux: `systemctl --user disable --now rt-transcriptor; rm ~/.config/systemd/user/rt-transcriptor.service; systemctl --user daemon-reload`
- Docker: `docker compose -f docker/compose.yaml down`, then `docker image rm rt-transcriptor:<tag>`
  and `docker builder prune` (the build cache is large).
- All: `claude mcp remove --scope user rt-transcriptor`; remove the symlink
  `~/.claude/skills/rt-transcriptor` (the link, not its target).

Then, only if wanted (the job folders hold recordings and transcripts): the data folder, the
caches (`~/.cache/rt-transcriptor`, the pinned repos in `~/.cache/huggingface`; Docker: the
`RT_MODELS_DIR` and `RT_DATA_DIR_HOST` folders), the settings folder, and the repository with its
`.venv` folders.

## Running parts by hand (development)

### Pipeline alone

```bash
cd pipeline
.venv/bin/rt-transcribe --platform-info                     # platform, backends, GPU, pins
.venv/bin/rt-transcribe ~/Desktop/call.mov -o /tmp/call_out --speakers 2
.venv/bin/rt-transcribe ~/Desktop/call.mov -o /tmp/call_out --mode model --debug
.venv/bin/rt-apply-edits /tmp/call_out my_edits.json
.venv/bin/rt-local-edit /tmp/call_out --model qwen3.5-9b     # model-mode post-edit on an existing folder
.venv/bin/rt-prefetch --check                               # are all pinned models cached?
```
Use the venv's executables directly; on Linux never `uv run` without the GPU extra.
The CLI needs no server; its output folder is the same as a job's `out/`.

### Server alone

```bash
cd server
RT_DATA_DIR=/tmp/rt-dev RT_PORT=8766 .venv/bin/rt-server           # separate data and port
.venv/bin/rt-server --no-mcp                                       # without /mcp/ (only with RT_PUBLIC_URL)
```
Point it at another pipeline with `RT_TRANSCRIBE_CMD` / `RT_APPLY_CMD` (the server tests use a
stub script this way). Do not run a second server on 8765 while the service is installed.

### MCP

There is no local MCP. `/mcp/` is served only with `RT_PUBLIC_URL`, for the agents of people who
log in with the Telegram bot's account (OAuth; `docs/interfaces.md` → MCP login). To try it on a
dev server: `RT_PUBLIC_URL=http://127.0.0.1:8766 RT_PORT=8766 .venv/bin/rt-server`, then
`claude mcp add --transport http rt-dev http://127.0.0.1:8766/mcp/` and log in with a user of
that server (`rt-server users add`). An old stdio registration: `claude mcp remove --scope user rt-transcriptor`.

## Tests

Both suites are offline unit tests (no models, no network, no GPU): the pipeline tests use a fake
`whisper` module and a fake `llama-server` (`tests/fake_llama_server.py`); the server tests use a
temporary `RT_DATA_DIR` and a stub pipeline.

```bash
cd pipeline && uv run --locked pytest        # macOS
cd server && uv run --locked pytest          # macOS / Linux
```

Linux pipeline: the installers sync with `--no-dev` (no pytest) and the GPU extra.
Sync the dev group *with the same extra*, then run the venv's interpreter:

```bash
cd pipeline && uv sync --locked --extra rocm && .venv/bin/python -m pytest      # or --extra cuda; no extra for CPU
```

Coverage: confidence grouping and the transcript-unchanged guarantee; the Hybrid router (in-process
and child routes, failure fallback); `LlamaCppLLM` against the fake server (template, greedy
stream, early stop, shutdown, crash); platform detection and profiles (incl. the refusal of
unsupported OSes); `TorchWhisper` fields and the checkpoint pin; `rt-prefetch` (per-platform
model list, offline check); the transcript files with and without diarization; server settings,
env-file parsing, process-group kill, and a real `Worker` cancelling a stub pipeline tree. Some tests
are skipped on platforms they do not apply to.

The recorder's tests (`recorder/tests`, see [recorder/README.md](../recorder/README.md)) drive real
browsers and **play test tones through the speakers** in Firefox: run them only when that is fine.

The quality gate for model or dependency changes is the eval set, not these tests
([architecture.md → Upgrading a pin safely](architecture.md#upgrading-a-pin-safely)).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `curl: connection refused` on :8765 | service not running → start it (table above); still failing → read the service log |
| `/health` → `"pipeline": {"error": ...}` | pipeline environment missing or broken → re-run the installer. An error is retried after 30 s (a success stays cached), so no restart is needed |
| job `failed`: `No Hugging Face token` | token not found → [Prerequisites](#prerequisites); for the Linux file, restart the service after adding it |
| `platform '…' is not supported` | Windows, an Intel Mac, or another OS: use macOS (Apple Silicon) or Linux, natively or in Docker on a Linux host |
| job `failed`: `--model X is not a known/pinned model` / `--llm X ...` | an option names an unpinned model → use a listed alias (`/health` → `pipeline.asr_backends`, `llms`) |
| job `failed`: `No audio track in X` / `ffmpeg could not read X` / `the audio track is empty` | not a readable recording |
| job `failed`: `interrupted by server restart` / `interrupted by server shutdown` / `timeout after Ns` | resubmit with `POST /jobs/{id}/rerun`; raise `RT_JOB_TIMEOUT` for very long files |
| job `failed`: `diarize worker failed (exit N)` | see `GET /jobs/{id}/log`; GPU problems retry on CPU automatically; persistent → check memory, the token's access to the pyannote model, `HF_HUB_OFFLINE` with an uncached model |
| HTTP 401 | `RT_API_KEY` is set: send `Authorization: Bearer …` |
| HTTP 403 `path outside RT_ALLOWED_DIRS` | add the folder to `RT_ALLOWED_DIRS` (path-separated) and restart, or upload with `POST /jobs` |
| HTTP 403 `cross-origin request refused` / 421 `Host not allowed` | a browser page or a non-loopback Host name → use 127.0.0.1, or add the name to `RT_ALLOWED_HOSTS` |
| HTTP 409 `job is running` / `job is queued` | wait (`wait_for_job`) before reading results, editing or rerunning |
| HTTP 409 `job is still stopping, retry` | purge of a job whose pipeline has not exited yet → retry after a few seconds |
| HTTP 422 on `/edits` | an index not in the raw transcript, an unknown key or a bad `lang`; nothing was applied |
| model mode: `result.local_edit_failed: true` | job log: Linux → llama.cpp missing (installer `--llm`) or GPU driver (Vulkan / CUDA); macOS → LLM not cached with `HF_HUB_OFFLINE=1` (`install.sh --llm`). The raw transcript is still delivered |
| Linux log: `a GPU is present but torch ... cannot use it` | a plain `uv sync` / `uv run` replaced the GPU torch build → re-run `install-linux.sh` |
| Linux: works only while logged in | `sudo loginctl enable-linger $USER` (owner) |
| very slow | `pipeline.gpu.profile` is `cpu` (no GPU access, missing `render`/`video` groups; Docker: devices or `RT_RENDER_GID`/`RT_VIDEO_GID` wrong) |
| first job very slow / fails offline | models not prefetched → installer `--prefetch` (the service runs with `HF_HUB_OFFLINE=1` only when everything is cached) |
| wrong languages in a mixed recording | check `debug_segments.json` (`debug` option) for language probabilities; force `lang` or restrict `langs`; give `speakers` |
| speakers split or merged wrongly | give `speakers` (or `min_speakers` / `max_speakers`); these are part of the diarization cache key, so a rerun with them diarizes again. To force a fresh diarization otherwise, delete `~/.cache/rt-transcriptor/diar/` |
| Docker: `/models is not writable for uid …` | create the three host folders before the first start and give them to `RT_UID` (`mkdir -p …; chown`) |
| Docker: diarization slow, log shows `HIPRTC_ERROR_COMPILATION` | the image lacks `libc6-dev` (a custom image): MIOpen cannot compile its kernels and pyannote falls back to the CPU |
| Docker on Windows / WSL2: `cuda.is_available() == False`, `Cannot load librocdxg.so` | not supported (no `/dev/kfd` in WSL2); use a Linux host |

### Expected warnings (harmless)

These lines appear in job logs and need no action:

| Line (fragment) | Why it is harmless |
|---|---|
| `torchcodec is not installed correctly` | pyannote's audio decoder; the pipeline passes the waveform in memory, so it is never used (no torchcodec build exists for ROCm) |
| `xnack 'Off' was requested` | ROCm notice about a memory-paging mode consumer GPUs do not use |
| `Flash attention / Memory efficient attention ... experimental` | torch on ROCm picks these attention kernels; results are unchanged |
| `MIOpen RNN ... failed ... falling back` | MIOpen cannot compile its fused RNN kernel; torch uses its own LSTM for pyannote, results are the same |
| `model-agnostic default max_length` | transformers notice from the Parakeet decoder (suppressed in the ASR worker; may still show once) |
| llama.cpp: Flash Attention over K/V rows on the CPU | a performance note of the HIP build for this model; editing stays fast |
| VRAM peak `0` / missing in `local_edit_log.json` | the VRAM sampler reads the amdgpu sysfs counter (`/sys/class/drm/card*/device/mem_info_vram_used`) or `nvidia-smi`; in a container these may be invisible: only the measurement is missing |
