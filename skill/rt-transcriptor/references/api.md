# rt-server HTTP API

Base URL `http://127.0.0.1:8765` (`RT_HOST`, `RT_PORT`). Interactive docs: `/docs`, schema `/openapi.json`.
When `RT_API_KEY` is set, every endpoint except `/health` — including `/mcp/` and `/docs` — needs
`Authorization: Bearer <key>` (or `X-API-Key: <key>`); otherwise 401. Requests must carry a
loopback `Host` (`127.0.0.1`, `localhost`, `[::1]`, plus names in `RT_ALLOWED_HOSTS`) and no
foreign `Origin` (421 / 403 otherwise): this blocks DNS-rebinding and cross-site requests from
web pages. Errors: `{"detail": "..."}` (422 validation errors: `detail` is a list of `{loc, msg}`).

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/health` | – | `{status, version, pipeline: {platform, implemented, vendor, torch_device, diar_device, default_asr, asr_backends, default_llm, llms, gpu, packages, ffmpeg, models} \| {error}, queued, running, auth}` |
| POST | `/jobs` | multipart `file=@x.mov`, `options='{"mode":"headless"}'` | job (201) |
| POST | `/jobs/from-path` | `{"path": "/abs/file", "options": {...}}` | job (201); `path` is a path on the **server** (in Docker: a container path such as `/work/a.mp4`; a client path is rewritten first when `RT_PATH_MAP` matches, and 403/404 messages show both); 422 relative path; 403 outside `RT_ALLOWED_DIRS` (native default: home; Docker: `/work`; symlinks resolved); 404 missing |
| GET | `/jobs?limit=50` | `limit` 1–500 | `[job]` newest first |
| GET | `/jobs/{id}` | – | job; 404 unknown id |
| DELETE | `/jobs/{id}?purge=false` | – | cancels a queued/running job (a finished job is returned unchanged) → job; `purge=true` also deletes the job folder + record → `{id, purged}` |
| POST | `/jobs/{id}/rerun` | `{"prompt": "...", "options": {...}}` | job re-queued at the back of the queue (same input, same folder, mp3 not redone; only the options sent change); 409 while queued/running. Earlier agent edits → `prev<N>_agent_edits*.json`, old raw → `transcript_raw.prev.json` |
| GET | `/jobs/{id}/transcript` | `format=json\|md\|txt\|srt`, `raw=false` | current transcript; `raw=true` → untouched ASR, always json (`format` ignored); 409 unless done |
| GET | `/jobs/{id}/edit-request` | – | `{request, rules, input_tsv, low_confidence}` — written when the pipeline finished; NOT updated by later edits; `low_confidence` = `index<TAB>word(p) …` per raw line ("" if none); 409 unless done |
| POST | `/jobs/{id}/edits` | `[{"i": 3, "text": "...", "lang": "uk"}]` (1–5000 items; `text` "" removes the line, an entry without `text` only changes `lang`) | `{applied, batch, utterances, message}`; all-or-nothing; 422 if an index is not in the raw transcript, `lang` is not uk/ru/en, or an entry has neither `text` nor `lang`; batches for one job are applied one at a time; 409 unless done |
| GET | `/jobs/{id}/files` | – | `[{name, bytes}]` |
| GET | `/jobs/{id}/files/{name}` | – | the file |
| GET | `/jobs/{id}/log?tail=80` | `tail` 1–5000 | pipeline log (text) |
| * | `/mcp/` | MCP streamable HTTP | same tools as `rt-mcp` |

Job: `{id, status: queued|running|done|failed|cancelled, created, started, finished, input_name,
options, error, stage?: {stage: extract|preprocess|diarize|asr|outputs|local_edit|done|failed, time, ...},
queue_position?, result?: {mode, edited_by, seconds, files, local_edit_failed, platform, asr_model},
agent_edited?}`. Times are Unix seconds. A rerun clears the old `stage`.

Options (`JobOptions`): `mode` headless|model (default headless) · `llm` · `speakers`,
`min_speakers`, `max_speakers` (1–20) · `lang` uk|ru|en · `langs` (e.g. `uk,en`) · `prompt`
(≤ 2000 chars) · `model` · `preproc` none|norm|speech|denoise|nlm · `no_diarize`, `no_mp3`,
`overlap`, `debug` (booleans). Unknown option names are rejected (422); an `llm` / `model` the
pipeline does not know (see `/health`) makes the job fail — only pinned models are loaded.

Example upload from another machine (`--form-string` keeps the JSON literal):
```bash
curl -s -X POST http://HOST:8765/jobs -H "Authorization: Bearer $RT_API_KEY" \
  -F file=@call.m4a --form-string 'options={"speakers": 2}'
```

One job runs at a time (whole GPU); others wait in the queue.
Server settings: `RT_DATA_DIR` (default `~/.local/share/rt-transcriptor`), `RT_API_KEY`,
`RT_ALLOWED_DIRS` (path-separated), `RT_JOB_TIMEOUT` (s, default 14400), `RT_TRANSCRIBE_CMD`,
`RT_APPLY_CMD`, `RT_ALLOWED_HOSTS` (extra Host names, comma-separated), `RT_PATH_MAP`
(`client_prefix=server_prefix;…`: split at the first `=`, absolute POSIX paths, longest
whole-component prefix wins, case-sensitive, applied before the `RT_ALLOWED_DIRS` check; the
transcript `source`, edit messages and logs are mapped back to client paths; an invalid value stops
the server at start); `rt-mcp` also reads
`RT_SERVER_URL` (default `http://127.0.0.1:8765`) and `RT_API_KEY`. `rt-server` refuses a
non-local `--host`/`RT_HOST` without `RT_API_KEY`. MCP tool errors carry the HTTP status and
`detail` (e.g. `HTTP 409: job is running`).
