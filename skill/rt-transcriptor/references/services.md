# Running the rt-transcriptor service

One `rt-server` per machine on `http://127.0.0.1:8765` (HTTP API + MCP at `/mcp/`), one job at
a time — native (macOS LaunchAgent, Linux systemd) or in the Linux Docker container
`rt-transcriptor`. Installation: `deploy.md`. Below: start/stop, logs, settings, data, paths,
troubleshooting.

## Is it running?

```bash
curl -s http://127.0.0.1:8765/health
docker ps -a --filter name=rt-transcriptor      # a row here → the Docker deployment
```
`status: ok` → running; `running` = id of the current job, `queued` = waiting jobs;
`auth: true` → a key is required (below). Connection refused → not running: use the table.
Never start a second server by hand while a service or the container is installed (port 8765 conflict).

## Control

| Action | macOS (LaunchAgent) | Linux native (systemd user unit) | Linux Docker (run in `$RT`) |
|---|---|---|---|
| status | `launchctl print gui/$(id -u)/com.rt-transcriptor.server \| head -30` | `systemctl --user status rt-transcriptor` | `docker ps -a --filter name=rt-transcriptor` |
| start | `launchctl kickstart gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user start rt-transcriptor` | `docker compose -f docker/compose.yaml up -d` |
| restart | `launchctl kickstart -k gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user restart rt-transcriptor` | `docker restart rt-transcriptor` |
| stop | `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user stop rt-transcriptor` | `docker compose -f docker/compose.yaml stop` |
| server log | `~/Library/Logs/rt-transcriptor.log` | `journalctl --user -u rt-transcriptor -n 100` | `docker logs --tail 100 rt-transcriptor` |
| shell / CLI inside | — | — | `docker exec -it rt-transcriptor bash` |
| starts | at login | at login; at boot after `sudo loginctl enable-linger $USER` | with the Docker daemon, per the compose `restart:` policy |
| crash restart | yes (KeepAlive) | yes (on failure, after 30 s) | per the compose `restart:` policy |
| memory cap | — | 16 GB (`MemoryMax`) | per compose limits, if set |

A job's own log is `GET /jobs/{id}/log` on every setup.

Stopping or restarting the service ends a running job: it is marked `failed` ("interrupted by
server shutdown", or "interrupted by server restart" when the server was killed); re-queue it
with `POST /jobs/{id}/rerun`. The job's whole process tree (pipeline, workers, ffmpeg,
llama-server) is ended with it (POSIX process group).

Manual start without a service (foreground, for debugging, native only): `$RT/server/.venv/bin/rt-server`.

## Settings

| | macOS | Linux native | Linux Docker |
|---|---|---|---|
| where | the LaunchAgent plist `EnvironmentVariables` (`~/Library/LaunchAgents/com.rt-transcriptor.server.plist`, mode 600) | `~/.config/rt-transcriptor/env` (systemd `EnvironmentFile`, mode 600) | the container environment in `docker/compose.yaml` / its env file |
| format | plist XML | `KEY=VALUE` lines, `#` comments | compose `environment:` / `KEY=VALUE` env file |
| apply | re-run `install.sh --launchd` (or edit + bootout/bootstrap) | `systemctl --user restart rt-transcriptor` | `docker compose -f docker/compose.yaml up -d` (recreates the container) |

Settings (all optional): `RT_API_KEY` (shared secret; required for a non-local `RT_HOST`) ·
`RT_ALLOWED_DIRS` (folders that `from-path` jobs may read, separated by `:`; native default:
the home folder; Docker: `/work`) · `RT_PATH_MAP` (Docker: host→container path prefixes, below) ·
`RT_DATA_DIR` · `RT_JOB_TIMEOUT` (s, default 14400) · `RT_HOST` / `RT_PORT` · `RT_ALLOWED_HOSTS` ·
`HF_TRANSCRIPTION_TOKEN` (Linux settings file / container env; see deploy.md) ·
`HF_HUB_OFFLINE=1` (set when all pinned models are cached: no network access at all).
The native installers rewrite only their own keys and keep the rest of the file.

**API key.** Set it in the settings (native: file or `RT_API_KEY=…` when running the installer,
which also passes it to the MCP registration; Docker: the container env), restart, then every
request except `/health` needs `Authorization: Bearer <key>`. Read it from the environment or
the file — never print it or ask the user to paste it into chat. Recommended on shared machines
and required before exposing the port beyond localhost.

**Files outside the allowed folders** (native: another disk, `/Volumes/...`, `/mnt/...`): add the
folder to `RT_ALLOWED_DIRS` and restart, or upload the file with multipart `POST /jobs`.

## Docker: files and paths

The server runs inside the container and reads only container paths. `transcribe_file(path)`
and `POST /jobs/from-path` therefore need a **container** path:
1. **`/work` mount** (recommended). The host folder mounted as `/work` (see `docker/compose.yaml`)
   is the drop folder; `RT_ALLOWED_DIRS=/work`. Copy or save the recording there and pass
   `/work/<relative path>`: host `<work dir>/calls/a.mp4` → `/work/calls/a.mp4`. Anything else
   (`/home/me/Downloads/a.mp4`) is 403 or "file not found".
2. **`RT_PATH_MAP`** (when set in the container env). Format
   `host_prefix=container_prefix;host_prefix2=container_prefix2`, e.g.
   `/home/me/rt-work=/work`. The server rewrites a path that starts with a host prefix to the
   container prefix before the `RT_ALLOWED_DIRS` check, so the agent may pass the host path
   (`/home/me/rt-work/a.mp4`). Unmapped paths are used as they are.
3. **Upload** (any file, no mount needed): multipart `POST /jobs` (no MCP tool for it):
   `curl -s -X POST http://127.0.0.1:8765/jobs -F file=@/home/me/a.mp4 --form-string 'options={"speakers": 2}'`.
   The file is copied into the job folder (`/data/jobs/<id>/input/`) and purged with the job.

Results live in the container (`/data/jobs/<id>/out/`): fetch them through the API
(`get_transcript`, `GET /jobs/{id}/files/{name}`) and write the deliverable on the host.

## Where things are

| | macOS / Linux native | Linux Docker (container path) |
|---|---|---|
| jobs (`<id>/input`, `<id>/out`, `pipeline.log`), `jobs.sqlite` | `~/.local/share/rt-transcriptor/` | `/data/` |
| Hugging Face models; Whisper checkpoint (Linux), llama.cpp, diarization cache | `~/.cache/huggingface/`; `~/.cache/rt-transcriptor/` | `/models/` |
| recordings for `from-path` | anywhere in `RT_ALLOWED_DIRS` (default home) | `/work/` |

Job folders keep the audio copy (mp3) and transcripts until purged
(`DELETE /jobs/{id}?purge=true`); offer that for sensitive recordings.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| connection refused | service / container not running → table above; still failing → read its log |
| `/health` → `pipeline.error` | pipeline env missing/broken → re-run the installer / rebuild the image |
| job `failed`: "No Hugging Face token" | token not found → deploy.md (token); restart the service / recreate the container after adding it |
| Linux native: log says "a GPU is present but torch … cannot use it" | someone ran a plain `uv sync` / `uv run` → re-run `install-linux.sh` |
| Docker: `pipeline.gpu.profile` is `cpu` / very slow | the GPU is not passed into the container → device mappings in `docker/compose.yaml` (AMD `/dev/kfd` + `/dev/dri`, NVIDIA Container Toolkit), user groups on the host |
| Linux native: works only while logged in | `sudo loginctl enable-linger $USER` (owner) |
| 403 "path outside RT_ALLOWED_DIRS" | native: settings → `RT_ALLOWED_DIRS`, or upload; Docker: pass a `/work/...` path, set `RT_PATH_MAP`, or upload |
| 404 "file not found" with a host path (Docker) | the container can't see host paths → `/work` path, `RT_PATH_MAP` or upload |
| 401 | key set on the server: send `Authorization: Bearer …`; native MCP: re-register with `-e RT_API_KEY=…` (installer `--mcp`) |
| model mode: `local_edit_failed: true` | job log (`GET /jobs/{id}/log`): Linux native → llama.cpp missing (installer `--llm`) or Vulkan driver; Docker → model not prefetched (`rt-prefetch --llm`) or GPU not passed in; the raw transcript is still delivered |
| very slow | `pipeline.gpu.profile` is `cpu`: expected ~realtime; on Linux check the render/video groups |
| harmless log lines | `torchcodec is not installed correctly` (waveforms are passed in memory), `xnack 'Off' was requested`, `Flash/Mem Efficient attention … experimental`, `MIOpen RNN … falling back` (torch's native RNN is used) — not errors. In a container the VRAM peak (e.g. `local_edit_log.json` `peak_gb`) may read `0` |
