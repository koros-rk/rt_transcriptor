# Running the rt-transcriptor service

One `rt-server` per machine on `http://127.0.0.1:8765` (HTTP API + MCP at `/mcp/`), one job at
a time. Installation: `deploy.md`. Below: start/stop, logs, settings, data, troubleshooting.

## Is it running?

```bash
curl -s http://127.0.0.1:8765/health        # Windows PowerShell: curl.exe -s http://127.0.0.1:8765/health
```
`status: ok` → running; `running` = id of the current job, `queued` = waiting jobs;
`auth: true` → a key is required (below). Connection refused → not running: use the table.
Never start a second server by hand while a service is installed (port 8765 conflict).

## Control by OS

| Action | macOS (LaunchAgent) | Linux (systemd user unit) | Windows (scheduled task) |
|---|---|---|---|
| status | `launchctl print gui/$(id -u)/com.rt-transcriptor.server \| head -30` | `systemctl --user status rt-transcriptor` | `Get-ScheduledTask rt-transcriptor \| Get-ScheduledTaskInfo` |
| start | `launchctl kickstart gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user start rt-transcriptor` | `Start-ScheduledTask rt-transcriptor` |
| restart | `launchctl kickstart -k gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user restart rt-transcriptor` | `Stop-ScheduledTask rt-transcriptor; Start-ScheduledTask rt-transcriptor` |
| stop | `launchctl bootout gui/$(id -u)/com.rt-transcriptor.server` | `systemctl --user stop rt-transcriptor` | `Stop-ScheduledTask rt-transcriptor` |
| logs | `~/Library/Logs/rt-transcriptor.log` | `journalctl --user -u rt-transcriptor -n 100` | `%LOCALAPPDATA%\rt-transcriptor\server.log` (rotated at 10 MB to `server.log.1`) |
| starts | at login | at login; at boot after `sudo loginctl enable-linger $USER` | at logon of the user |
| crash restart | yes (KeepAlive) | yes (on failure, after 30 s) | yes, up to 3× (1 min apart) |
| memory cap | — | 16 GB (`MemoryMax`) | — |

Windows fallback: if the installer could not register a task it created a Startup-folder
shortcut instead (`shell:startup\rt-transcriptor.lnk`, no crash restart). Control it with:
start `Start-Process server\.venv\Scripts\pythonw.exe -ArgumentList '-m','rt_server.background'`;
stop: end the `pythonw.exe` process whose command line contains `rt_server.background`
(`Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | ? CommandLine -match 'rt_server\.background' | Invoke-CimMethod -MethodName Terminate`).

Stopping or restarting the service ends a running job: it is marked `failed` ("interrupted by
server shutdown", or "interrupted by server restart" when the server was killed); re-queue it with `POST /jobs/{id}/rerun`. The job's whole process tree
(pipeline, workers, ffmpeg, llama-server) is ended with it on every OS (POSIX process group;
Windows Job Object).

Manual start without a service (foreground, for debugging): macOS/Linux
`$RT/server/.venv/bin/rt-server`; Windows `server\.venv\Scripts\python.exe -m rt_server.background`
(reads the settings file; output goes to `server.log`).

## Settings

| | macOS | Linux | Windows |
|---|---|---|---|
| where | the LaunchAgent plist `EnvironmentVariables` (`~/Library/LaunchAgents/com.rt-transcriptor.server.plist`, mode 600) | `~/.config/rt-transcriptor/env` (systemd `EnvironmentFile`, mode 600) | `%APPDATA%\rt-transcriptor\env` |
| format | plist XML | `KEY=VALUE` lines, `#` comments | `KEY=VALUE` lines, `#` comments |
| apply | re-run `install.sh --launchd` (or edit + bootout/bootstrap) | `systemctl --user restart rt-transcriptor` | restart the task |

Settings (all optional): `RT_API_KEY` (shared secret; required for a non-local `RT_HOST`) ·
`RT_ALLOWED_DIRS` (folders that `from-path` jobs may read, separated by `:` — Windows `;`;
default: the home folder) · `RT_DATA_DIR` · `RT_JOB_TIMEOUT` (s, default 14400) · `RT_HOST` /
`RT_PORT` · `RT_ALLOWED_HOSTS` · `HF_TRANSCRIPTION_TOKEN` (Linux/Windows file only; see deploy.md) ·
`HF_HUB_OFFLINE=1` (set by the installers when all pinned models are cached: no network access
at all). Windows also gets `RT_EXPERIMENTAL_PLATFORM=1` from its installer (unvalidated platform).
The installers rewrite only their own keys and keep the rest of the file.

**API key.** Set it in the settings file (or with `RT_API_KEY=…` in the environment when running
the installer, which also passes it to the MCP registration), restart, then every request
except `/health` needs `Authorization: Bearer <key>`. Read it from the environment or the file
— never print it or ask the user to paste it into chat. Recommended on shared machines and
required before exposing the port beyond localhost.

**Files outside home** (another drive, `/Volumes/...`, `D:\Recordings`): add the folder to
`RT_ALLOWED_DIRS` and restart, or upload the file with multipart `POST /jobs`.

## Where things are

| | macOS / Linux | Windows |
|---|---|---|
| jobs (`<id>/input`, `<id>/out`, `pipeline.log`), `jobs.sqlite` | `~/.local/share/rt-transcriptor/` | `%LOCALAPPDATA%\rt-transcriptor\` |
| Hugging Face models | `~/.cache/huggingface/` | `%USERPROFILE%\.cache\huggingface\` |
| Whisper checkpoint (Linux/Windows), llama.cpp, diarization cache | `~/.cache/rt-transcriptor/` | `%USERPROFILE%\.cache\rt-transcriptor\` |

Job folders keep the audio copy (mp3) and transcripts until purged
(`DELETE /jobs/{id}?purge=true`); offer that for sensitive recordings.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| connection refused | service not running → table above; still failing → read its log |
| `/health` → `pipeline.error` | pipeline env missing/broken → re-run the installer |
| job `failed`: "No Hugging Face token" | token not found → deploy.md (token); restart the service after adding it to the settings file |
| job `failed`: "not validated yet … RT_EXPERIMENTAL_PLATFORM" | Windows (or another unvalidated setup) without the flag → it belongs in the settings file; re-run the Windows installer with `-Service` |
| Linux: log says "a GPU is present but torch … cannot use it" | someone ran a plain `uv sync` / `uv run` → re-run `install-linux.sh` |
| Linux: works only while logged in | `sudo loginctl enable-linger $USER` (owner) |
| 403 "path outside RT_ALLOWED_DIRS" | settings → `RT_ALLOWED_DIRS`, or upload |
| 401 | key set on the server: send `Authorization: Bearer …`; MCP: re-register with `-e RT_API_KEY=…` (installer `--mcp`) |
| model mode: `local_edit_failed: true` | job log (`GET /jobs/{id}/log`): Linux/Windows → llama.cpp missing (installer `--llm` / `-Llm`) or GPU driver (Vulkan/CUDA); the raw transcript is still delivered |
| very slow | `pipeline.gpu.profile` is `cpu` (Windows without NVIDIA, or no GPU access): expected ~realtime; on Linux check the render/video groups |
| Windows: a console window flashes, or Cyrillic shows as `?` in logs | report it: the service is meant to be windowless and UTF-8 (`PYTHONUTF8=1`); collect `server.log` and the job's `pipeline.log` |
