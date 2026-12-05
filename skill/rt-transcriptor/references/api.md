# rt-server HTTP API

Base URL `http://127.0.0.1:8765` (`RT_HOST`, `RT_PORT`). Interactive docs: `/docs`.
When `RT_API_KEY` is set, every endpoint except `/health` needs `Authorization: Bearer <key>`
(or `X-API-Key: <key>`). Errors: `{"detail": "..."}` with 4xx.

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/health` | – | `{status, version, pipeline: {platform, implemented, asr_backends, llms, ...}, queued, running, auth}` |
| POST | `/jobs` | multipart `file=@x.mov`, `options='{"mode":"headless"}'` | job (201) |
| POST | `/jobs/from-path` | `{"path": "/abs/file", "options": {...}}` | job (201); 403 outside `RT_ALLOWED_DIRS` (default: home) |
| GET | `/jobs?limit=50` | – | `[job]` newest first |
| GET | `/jobs/{id}` | – | job |
| DELETE | `/jobs/{id}?purge=false` | – | cancel queued/running; `purge=true` also deletes files + record |
| POST | `/jobs/{id}/rerun` | `{"prompt": "...", "options": {...}}` | job re-queued (same input, same folder, mp3 not redone; earlier agent edits → `prev_agent_edits*.json`) |
| GET | `/jobs/{id}/transcript` | `format=json\|md\|txt\|srt`, `raw=false` | current transcript (`raw=true`: untouched ASR json) |
| GET | `/jobs/{id}/edit-request` | – | `{request, rules, input_tsv}` |
| POST | `/jobs/{id}/edits` | `[{"i": 3, "text": "...", "lang": "uk"}]` | `{applied, batch, utterances}`; 422 if an index is not in the raw transcript (nothing applied) |
| GET | `/jobs/{id}/files` | – | `[{name, bytes}]` |
| GET | `/jobs/{id}/files/{name}` | – | the file |
| GET | `/jobs/{id}/log?tail=80` | – | pipeline log (text) |
| * | `/mcp/` | MCP streamable HTTP | same tools as `rt-mcp` |

Job: `{id, status: queued|running|done|failed|cancelled, created, started, finished, input_name,
options, error, stage?: {stage: extract|preprocess|diarize|asr|outputs|local_edit|done, ...},
queue_position?, result?: {mode, edited_by, seconds, files, local_edit_failed, platform, asr_model},
agent_edited?}`.

Options: see SKILL.md §6. One job runs at a time (whole GPU); others wait in the queue.
Server settings: `RT_DATA_DIR` (default `~/.local/share/rt-transcriptor`), `RT_API_KEY`,
`RT_ALLOWED_DIRS` (path-separated), `RT_JOB_TIMEOUT` (s, default 14400), `RT_TRANSCRIBE_CMD`,
`RT_APPLY_CMD`. A non-local `RT_HOST` requires `RT_API_KEY`.
