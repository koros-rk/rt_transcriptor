# Interfaces

Everything one part of the system exposes to another. Internal Python interfaces of the pipeline
(Platform, AsrBackend, LocalLLM, Hybrid, child workers, llama-server) are in
[pipeline.md → Internal interfaces](pipeline.md#internal-interfaces).

Supported targets: the **macOS** service (Apple Silicon, native) and the **Linux** service, native
(systemd) or as a **Linux Docker container**. Windows is not supported.

- [Pipeline CLIs](#pipeline-clis)
- [Environment variables](#environment-variables)
- [Files a job writes](#files-a-job-writes)
- [Server ↔ pipeline](#server--pipeline)
- [HTTP API](#http-api)
- [MCP tools](#mcp-tools)
- [Running in a container](#running-in-a-container)
- [Skill ↔ server](#skill--server)

## Pipeline CLIs

All three are console scripts of `pipeline/.venv/bin/`. Progress and diagnostics go to **stderr** as `[HH:MM:SS] message` lines; **stdout**
carries only the result line described per command.

### `rt-transcribe`

```
rt-transcribe INPUT [-o OUT_DIR] [--mode headless|model] [--llm NAME] [options]
rt-transcribe --platform-info
```

| Argument | Default | Meaning |
|---|---|---|
| `INPUT` | – (required unless `--platform-info`) | video or audio file, anything ffmpeg reads |
| `-o`, `--out DIR` | `<input dir>/<input stem>_transcript` | output folder (created) |
| `--mode` | `headless` | `headless`: raw transcript + edit request; `model`: also post-edited by a local LLM |
| `--llm NAME` | platform default `qwen3.5-9b` | local LLM for `--mode model`: alias or its pinned repo (mac aliases: `qwen3.5-9b`, `qwen3.5-4b`, `gemma3-12b`, `qwen3-14b`; Linux: `qwen3.5-9b`) |
| `--lang X` | per-turn detection | force one Whisper language code for every turn |
| `--langs LIST` | `uk,ru,en` | languages allowed in per-turn detection (Whisper codes) |
| `--model NAME` | `hybrid` | ASR backend, see [pipeline.md](pipeline.md#asrbackend) (`hybrid[:whisper[:alt[:russian]]]`); `hybrid:turbo:parakeet-uk` = Russian in Whisper |
| `--prompt TEXT` | – | Whisper initial prompt (names, terms); affects Whisper turns only (on Linux: none by default, Russian goes to GigaAM) |
| `--prompt-file FILE` | – | read the prompt from a UTF-8 file (wins over `--prompt`) |
| `--terms FILE` | – | domain terms, see [Terms file](#terms-file): names written as they sound are replaced, the list goes to the final editor |
| `--pad S` | 0.15 | seconds of audio added on each side of a turn |
| `--no-context` | context on | do not append the speaker's previous same-language text to the prompt |
| `--beams N` | 1 | beam width (transformers Whisper backends only) |
| `--overlap` | off | use pyannote's regular (overlapping) turns instead of exclusive ones |
| `--preproc` | `norm` | `none`, `norm`, `speech`, `denoise`, `nlm` (ASR input only) |
| `--min-turn S` | 0.5 | drop diarization turns shorter than this |
| `--speakers N`, `--min-speakers N`, `--max-speakers N` | – | passed to pyannote; part of the diarization cache key |
| `--no-diarize` | off | label everything `SPEAKER_00` (see [pipeline.md](pipeline.md#3-diarization-and-turns)) |
| `--device D` | platform (`mps` / `cuda` / `cpu`) | diarization device |
| `--no-mp3` | mp3 kept | do not write `<stem>.mp3` |
| `--keep-wav` | off | keep `audio.wav` / `audio_<preproc>.wav` |
| `--debug` | off | write `debug_segments.json` |
| `--platform-info` | – | print `Platform.describe(full=True)` as JSON and exit |

| Exit | stdout | stderr |
|---|---|---|
| 0 | absolute path of `<out>/transcript.md` (one line); with `--platform-info`: the JSON | progress log, child output (pyannote, llama-server) |
| 1 | – | `error: <message>` for user-facing failures: bad mode/model/language/preproc, input not found or unreadable (`cannot read X`), no audio track, ffmpeg failure, no Hugging Face token, unsupported/unvalidated platform, `<stage> worker failed (exit N); see the log above`. Any other exception: a Python traceback |
| 2 | – | argparse usage error (e.g. no `INPUT`) |
| 143 | – | terminated by SIGTERM (cleanup ran; `pipeline_status.json` = `failed`) |

A local-edit failure in model mode is **not** a pipeline failure: exit 0, `result.json`
`local_edit_failed: true`.

### Terms file

UTF-8, one term per line, `#` starts a comment. `=` adds how the term is said, when its spelling does not tell:

```
# products
Asterisk
RabbitMQ = ребітемкю, ребіт
```

A fragment of 1-3 words that sounds like a term becomes that term; the confidence list follows. Cyrillic
terms and abbreviations (`TCP`) are matched only when the line has `= …`; without it they only reach the
final editor. A form after `=` that is matched exactly counts even when it is short (`SQL = сікл`) or looks like a
diminutive of an ordinary word; real words of the frequency lists are never replaced. A replaced word loses its case ending. Keeping the lists and choosing one per recording is
the caller's job. How the matching works: [pipeline.md](pipeline.md#domain-terms---terms).

### `rt-apply-edits`

```
rt-apply-edits <transcript_dir> <edits.json>
```

`edits.json` is a JSON array of objects `{"i": <raw index>, "text"?: "<new text, empty removes the
line>", "lang"?: "uk|ru|en"}`; `i` may be an integer or a string of digits. Algorithm:

1. `transcript.json` without `"edited": true` is a fresh ASR output: it becomes the new
   `transcript_raw.json` (an existing different raw file is moved to `transcript_raw.prev.json`,
   with a note on stderr). An edited `transcript.json` without `transcript_raw.json` is an error.
2. Every `i` must be < the number of raw utterances; otherwise nothing is applied.
3. Current texts and languages are keyed by raw index (`orig_i`), so earlier edit files stay
   applied. `text` replaces the line (stripped; `""` removes it). An object without `text` only
   relabels `lang`.
4. Without `lang`, a single-language `uk`/`ru` line whose new text clearly has only Ukrainian
   markers (і, ї, є, ґ or common words like "дякую", "добре") or only Russian ones (ы, э, ъ, ё,
   "спасибо", "хорошо", …) is relabelled.
5. All four `transcript.*` files are re-rendered from the raw meta with `"edited": true`; each
   kept utterance gets `orig_i`.

| Exit | stdout | stderr |
|---|---|---|
| 0 | `N edits applied, R -> U utterances: <dir>/transcript.md` | optional `note: transcript.json is a new ASR run; ...` |
| 1 | – | the usage text (wrong argument count) or the error: `no transcript.json in DIR`, `cannot read edits ...`, `edits must be a JSON array of objects ...`, `... is already edited but transcript_raw.json is missing ...`, `edits reference indices not in transcript_raw.json (0..N): [...]; nothing applied` |

### `rt-local-edit`

```
rt-local-edit <transcript_dir> [--model NAME] [--chunk-words 600] [--split-words 60]
              [--max-old-words 5] [--min-sim 0.5] [--allow-inflection] [--max-tokens 1200]
```

Normally started by `rt-transcribe --mode model` as `python -m rt_pipeline.local_edit DIR --model
LLM` (default options). It can be run by hand on any transcript folder. Writes
`edits_local.json`, `edits_local_pairs.json`, applies the edits (as `rt-apply-edits`) and writes
`local_edit_log.json`; the same statistics are printed as one JSON line on **stderr**. Exit 0 on
success; any error (model cannot load, llama-server missing or crashing, no `transcript.json`) is
a traceback and exit 1. Exit 2 (usage error) when `--model` is not a known/pinned model: it must be
one of the platform's LLM aliases or their repos, or an existing local folder, unless
`RT_ALLOW_UNPINNED=1` (the same rule as `rt-transcribe`).

### Workers

`python -m rt_pipeline.workers diarize ...` and `... asr ...` are internal; see
[pipeline.md → Child workers](pipeline.md#child-workers-python--m-rt_pipelineworkers).

## Environment variables

### Pipeline

| Variable | Default | Effect |
|---|---|---|
| `HF_TRANSCRIPTION_TOKEN`, `HF_TOKEN` | – | Hugging Face token for the gated pyannote model. Lookup order: these two → `$HF_HOME/token` (`hf auth login`) → macOS: `HF_TRANSCRIPTION_TOKEN` printed by an interactive `zsh -ic` (i.e. exported in `~/.zshrc`); Linux: a `HF_TRANSCRIPTION_TOKEN=` / `HF_TOKEN=` line in the settings file `<config_dir>/env`. Never logged |
| `HF_HOME` | `~/.cache/huggingface` | Hugging Face cache and token file location |
| `HF_HUB_OFFLINE` | unset | `1` = never contact the Hub (set by the installers for the service when all pinned models are cached) |
| `HF_HUB_DOWNLOAD_TIMEOUT` / `HF_HUB_ETAG_TIMEOUT` | set to 60 / 20 if unset | fail instead of hanging on a stalled download |
| `HF_HUB_DISABLE_PROGRESS_BARS` | set to 1 if unset | keeps progress bars out of job logs |
| `RT_CACHE_DIR` | `~/.cache/rt-transcriptor` | diarization cache (`diar/`), openai-whisper checkpoint (`whisper/`), llama.cpp build (`llama.cpp/<tag>/`) |
| `RT_PLATFORM` | auto | force `mac` or `linux` |
| `RT_GPU_PROFILE` | from the torch build | Linux: `rocm`, `cuda` or `cpu` |
| `RT_ALLOW_UNPINNED` | unset | `1` = accept any Hugging Face repo for `rt-transcribe --model` / `--llm` and `rt-local-edit --model` (mac; Linux LLMs must still be in `GGUF_MODELS`) |
| `RT_WORD_CONFIDENCE` | `1` | `0` = no per-word confidence (no `word_confidence.json`, no `edit_confidence.tsv`) |
| `RT_LLAMA_SERVER` | – | path of a `llama-server` binary to use instead of the installed one |
| `XDG_CONFIG_HOME` | – | locates the settings folder `<config_dir>` (see below) |
| `KMP_DUPLICATE_LIB_OK` | set to `TRUE` on macOS | torch and MLX both ship libomp |

`<config_dir>` = `$XDG_CONFIG_HOME/rt-transcriptor` (default `~/.config/rt-transcriptor`). Its `env` file has `KEY=VALUE` lines (`#`
comments, optional `export `, optional quotes, a UTF-8 BOM is tolerated).

### Server and MCP

| Variable | Default | Effect |
|---|---|---|
| `RT_HOST` | `127.0.0.1` | bind address (`--host` overrides); a non-loopback address requires `RT_API_KEY` |
| `RT_PORT` | `8765` | port (`--port` overrides) |
| `RT_DATA_DIR` | `~/.local/share/rt-transcriptor` (container: `/data`) | `jobs.sqlite`, `jobs/<id>/` |
| `RT_API_KEY` | – | shared secret; see [Authentication](#authentication-and-request-guard) |
| `RT_ALLOWED_DIRS` | the home folder (container: `/work`) | folders `POST /jobs/from-path` may read, separated by `:` (symlinks resolved before the check) |
| `RT_PATH_MAP` | – | client path → server path prefixes for clients that do not share the server's filesystem (container): `client_prefix=server_prefix;...`; see [Path mapping](#path-mapping-rt_path_map) |
| `RT_ALLOWED_HOSTS` | – | extra accepted `Host` names, comma-separated; `*` = any |
| `RT_JOB_TIMEOUT` | `14400` (4 h) | seconds before a running job is terminated |
| `RT_PIPELINE` | `local` | where the models run: `local` = the pipeline on this machine; `modal` = the same pipeline on a Modal GPU ([operations.md](operations.md#hosted-railway--modal)): headless mode only (`mode: "model"` → 422), jobs survive a server restart |
| `RT_MODAL_MAX_HOURS`, `RT_MODAL_WAIT` | `4`, `900` | Modal: longest recording; seconds to wait for a free GPU |
| `MODAL_ENVIRONMENT`, `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` | – | Modal: environment of the app and the credentials |
| `RT_BOT_KEY`, `RT_BOT_ADMINS`, `RT_QUOTA_HOURS` | –, –, `0` | Telegram bot: [operations.md](operations.md#telegram-bot). The routes `/bot/*` (`server/src/rt_server/bot_api.py`) need `X-RT-Bot-Key` and refuse everything that came through a proxy |
| `RT_EDITORS` | – (off) | `haiku`: a model edits the transcripts of recordings (extension and bot) before anybody gets them; needs `ANTHROPIC_API_KEY`. Until then the status is `editing`, after a failure `edit_failed`, and the transcript routes answer 409. `/jobs` and MCP are not affected. Design: [transcript-editor.md](design/transcript-editor.md) |
| `RT_DEFAULT_TERMS`, `RT_DEFAULT_TERMS_FILE` | – | the server's [terms](#terms-file) for every job and recording that names none: the text itself (a literal `\n` counts as a line break when the value has no real one) or a file path; the first one set wins. Checked like `options.terms`; a bad value stops the start (the message names the variable, not the text). Read at start |
| `RT_EDITOR_MONTHLY_USD` | `0` (no limit) | no new requests to the paid model once a month's spend reaches this; `/health` shows the spend |
| `RT_PUBLIC_URL` | – (off) | the server's public address, e.g. `https://rt.example.com`: turns on the agents' login to MCP (OAuth 2.1, [MCP login](#mcp-login)). Unset = `/mcp/` is the local admin's only, and through the proxy it answers 404 |
| `RT_OAUTH_REDIRECTS` | `https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback` | redirect URIs an agent may register besides `http://localhost` / `127.0.0.1` / `[::1]` (any port) |
| `RT_CLIENT_IP_HEADER` | – | only behind a hosted proxy that is not on this machine (Railway: `x-real-ip`): the header with the client's address. Every request not from loopback then counts as public |
| `RT_INIT_USER`, `RT_INIT_PASSWORD_HASH` | – | first user, created at start if missing (`rt-server users hash` prints the hash) |
| `RT_TRANSCRIBE_CMD` | `<repo>/pipeline/.venv/bin/rt-transcribe`; Modal: `<repo>/remote/.venv/bin/rt-transcribe-modal` | pipeline command |
| `RT_APPLY_CMD` | `<repo>/pipeline/.venv/bin/rt-apply-edits` | used by `POST /jobs/{id}/edits` |
| `RT_SERVER_URL` | `http://<RT_HOST>:<RT_PORT>` (`0.0.0.0` → `127.0.0.1`, `::` → `[::1]`) | where `rt-mcp` sends its HTTP requests (the tools mounted in rt-server call it directly) |
| `RT_RETENTION_DAYS` | `14` | recordings and **all** jobs, also those made through `/jobs`, MCP or the skill, are deleted this many days after they finished (checked hourly, counted in the server log); `0` = keep forever. For `/jobs` jobs the time counts at the earliest from the first start with retention on, so an upgrade does not delete old ones at once |
| `RT_NOTIFY_URL` | – | webhook receiver for recording events (see Public API → Webhooks) |
| `RT_NOTIFY_SECRET` | – | HMAC key for the `X-RT-Signature` header of webhooks |

The server process passes its whole environment to the pipeline, so pipeline variables
(`HF_HUB_OFFLINE`, `RT_WORD_CONFIDENCE`, …) are set in the service
configuration. Where that configuration lives per OS: [operations.md → Settings](operations.md#settings).

## Files a job writes

Server jobs: `<data>/jobs/<id>/` with `input/<file>` (multipart uploads only), `out/` (the
pipeline's output folder), `pipeline.log` and `terms.txt` (the job's domain terms, mode 600, only when it
has any; outside `out/`, so no file route serves it). A CLI run writes only the output folder.

| File | Writer | Readers | When |
|---|---|---|---|
| `pipeline_status.json` | `rt-transcribe` | server (`stage` in every job view) | from the first stage on |
| `transcript.md`, `.txt`, `.srt`, `.json` | `rt-transcribe`; rewritten by `rt-apply-edits` | server `/transcript`, agent, user | always |
| `transcript_raw.json` | `rt-apply-edits` (first edit after an ASR run) | `rt-apply-edits`, server `/transcript?raw=true` | after the first applied edit (model mode: after the local edit) |
| `transcript_raw.prev.json` | server `rerun` or `rt-apply-edits` | people | after a rerun |
| `<input stem>.mp3` | `rt-transcribe` (ffmpeg) | user | unless `--no-mp3` / `no_mp3` (reruns always pass `--no-mp3`) |
| `word_confidence.json` | `rt-transcribe` | `rt-transcribe` (→ `edit_confidence.tsv`), agent via `/files` | when the backend produced scores |
| `terms_applied.json` | `rt-transcribe` | people | with `--terms`: `[{"i": <raw index>, "from", "to"}]` |
| `edit_terms.txt` | `rt-transcribe` | final editor | with `--terms`: the given terms; `edit_request.json` then has `terms` |
| `edit_request.json` | `rt-transcribe` | server `/edit-request`, agent | always (end of run) |
| `edit_input.tsv` | `rt-transcribe` | server `/edit-request` (`input_tsv`) | always |
| `edit_unclear.tsv` | `rt-transcribe` | server editor (`unclear`), agent | places with several unsure words nearby, `<raw index>\t<fragment>`; deleted when there are none |
| `edit_rules.md` | `rt-transcribe` (copy of `prompts/correct.md`) | server `/edit-request` (`rules`) | always |
| `edit_confidence.tsv` | `rt-transcribe` | server `/edit-request` (`low_confidence`) | when a word is below its threshold; deleted otherwise |
| `edits_local.json`, `edits_local_pairs.json`, `local_edit_log.json` | `rt-local-edit` | people | model mode (deleted at the start of every pipeline run, so a headless rerun leaves none) |
| `agent_edits_NNN.json`, `agent_edits.json` | server `POST /edits` | `rt-apply-edits` (the batch), server (`agent_edited`) | after agent edits |
| `prev<G>_agent_edits*.json` | server `rerun` (rename) | people | after a rerun of an edited job; `G` = 1, 2, … per generation |
| `result.json` | `rt-transcribe` | server (`result` in the job view) | at the end of a successful run |
| `debug_segments.json` | `rt-transcribe` | people | `--debug` / `debug` |
| `pipeline.log` (job folder, not `out/`) | server (header lines) + the pipeline's stdout/stderr | server `/log`, `error` of a failed job | every run (appended) |

### `pipeline_status.json`

```json
{"stage": "asr", "time": 1765000000.0, "turns": 143}
```
`stage` ∈ `extract`, `preprocess`, `diarize` (+ `duration_sec`), `asr` (+ `turns`), `outputs`,
`local_edit` (+ `llm`); with `RT_PIPELINE=modal` also `upload`, `waiting_gpu`, `download`; `done` (+ `seconds`), `failed` (+ `failed_stage`, `error`). `time` is Unix
seconds. A failure before the output folder exists (bad options, missing input) writes no status.

### `transcript.json`

```json
{
  "source": "/abs/path/call.mov",
  "asr_model": "hybrid",
  "lang": "auto (en, ru, uk)",
  "speakers": 2,
  "duration_sec": 917.4,
  "edited": true,
  "utterances": [
    {"speaker": "Спікер 1", "start": 0.06, "end": 2.5, "lang": "uk", "text": "Добрий день!", "orig_i": 0}
  ]
}
```
- `lang` (top level): the `--lang` value, or `auto (<sorted languages found>)`.
- `utterances[].lang`: `uk`, `ru`, `en` or a merge such as `uk+en`; times in seconds (2 decimals).
- `edited` and `orig_i` appear only after an edit (agent or local model). `orig_i` = index in
  `transcript_raw.json`. Removed lines are absent.

### `transcript.md`, `.txt`, `.srt`

```
# Транскрипція: call.mov

_Модель: hybrid · мова: auto (en, uk) · спікерів: 2_

**[00:00:00] Спікер 1** `uk`: Добрий день!
```
`.txt`: `[HH:MM:SS] Спікер N: text` per line. `.srt`: one cue per utterance,
`HH:MM:SS,mmm --> HH:MM:SS,mmm`, text `Спікер N: text`.

### `word_confidence.json`

```json
{"about": "Per-word ASR confidence of the raw transcript ...",
 "low_threshold": {"whisper": 0.8, "parakeet": 0.8},
 "utterances": [{"i": 0, "speaker": "Спікер 1", "words": [["Добрий", 0.97, "parakeet"], ["день!", 0.93, "parakeet"]]}]}
```
One row per raw utterance (`i` = raw index). The words joined with single spaces equal the raw
line's text. `p` = mean token probability 0..1 of model `whisper` or `parakeet`; compare only with
`low_threshold[model]`. A line without scores has `"words": []`; no scores at all → no file. Not
updated by edits; recomputed by a rerun.

### Edit request files

`edit_input.tsv` — one line per *current* utterance at the end of the run:
`<raw index>\t<speaker>\t<lang>\t<text>` (raw index = `orig_i` when present).

`edit_confidence.tsv` — `<raw index>\t<word>(<p>) <word>(<p>) ...` for raw lines with words where
`p < low_threshold[model]` (`p` with two decimals).

`edit_request.json`:
```json
{
  "task": "post-edit the ASR transcript into a readable transcript",
  "state": "raw ASR",
  "rules": "edit_rules.md",
  "input": "edit_input.tsv  (index<TAB>speaker<TAB>lang<TAB>text; index = raw utterance index)",
  "output": "JSON array of changed lines only: [{\"i\": N, \"text\": \"...\", \"lang\": \"uk|ru|en\" (optional)}]; text \"\" removes the line",
  "apply": "rt-apply-edits <out dir> <edits.json>   (or POST /jobs/<id>/edits on the server)",
  "notes": "Long transcripts: edit in chunks of ~60 lines, one edits file per chunk, applied in order.",
  "confidence": "edit_confidence.tsv  (...)"
}
```
`state` is `already post-edited by local model <llm>` after a successful model-mode edit.
`confidence` is present only when `edit_confidence.tsv` exists. These files are written once per
pipeline run and are **not** updated by later agent edits.

### Model-mode files

- `edits_local.json`: `[{"i": <raw index>, "text": "<new line>"}, ...]` (accepted edits).
- `edits_local_pairs.json`: per proposed pair `{"i", "to", "old", "new", "reject"}` (`to` = the
  line it was applied to after re-targeting, `reject` = reason or `null`), per drop
  `{"i", "drop": true, "ok"}`, per unparsable chunk `{"chunk": <first index>, "unparsed": "<≤2000 chars>"}`.
- `local_edit_log.json`: `{"model", "load_s", "edit_s", "out_tokens", "edited_lines", "pairs",
  "rejected", "parse_fail_chunks", "peak_gb"}`. `out_tokens` counts stream pieces (on llama.cpp
  they are re-split at newlines, so it reads higher than on the Mac).

### Agent edit files

`agent_edits_NNN.json` (`NNN` = 001, 002, …): one batch as sent, `[{"i", "text", "lang"?}]`.
`agent_edits.json`: all batches concatenated, in order.

### `result.json`

```json
{
  "out_dir": "/abs/out", "mode": "headless", "edited_by": null, "seconds": 93.4,
  "files": ["call.mp3", "edit_input.tsv", "..."],
  "source": "/abs/call.mov", "pipeline_version": "0.1.0", "platform": "mac", "asr_model": "hybrid",
  "local_edit_failed": false,
  "environment": {"platform": "mac", "implemented": true, "vendor": "apple", "...": "describe(full=True)"}
}
```
`files` lists the output folder at the end of the run (without `pipeline_status.json`).
`environment` = `Platform.describe(full=True)`: GPU, package versions, ffmpeg version and model pins.

### `debug_segments.json`

One object per ASR segment (kept or dropped): `{"speaker", "start", "dur", "lang", "probs":
{lang: p}, "no_speech", "logprob", "dropped", "text"}`.

## Server ↔ pipeline

### Starting a job

The worker thread claims the oldest queued job (`coalesce(queued_at, created)`) atomically and
runs:

```
<RT_TRANSCRIBE_CMD> <input path> -o <data>/jobs/<id>/out [--flag=value ...] [--bool-flag ...]
```

- `RT_TRANSCRIBE_CMD` defaults to `pipeline/.venv/bin/rt-transcribe`.
- Options map to flags (`jobs.FLAGS`): `mode → --mode`, `llm → --llm`, `model → --model`,
  `lang → --lang`, `langs → --langs`, `prompt → --prompt`, `preproc → --preproc`,
  `speakers → --speakers`, `min_speakers → --min-speakers`, `max_speakers → --max-speakers`;
  booleans `no_diarize`, `no_mp3`, `overlap`, `debug` → `--no-diarize` etc. Values use the
  `--flag=value` form so a value starting with `-` is not read as a flag. Empty / false / null
  options are omitted.
- `--terms <data>/jobs/<id>/terms.txt` when the job has terms, for `rt-transcribe` and
  `rt-transcribe-modal` alike (on Modal the file goes with the audio as `in/terms.txt`). The file is
  the job's own copy, written before the job is queued: every run of the job, a rerun or the bot's
  retry included, reads the same terms. The server never logs their text.
- stdout and stderr go to `<data>/jobs/<id>/pipeline.log` (appended), after a header line
  `=== YYYY-MM-DD HH:MM:SS run: <command> <input> ...`.
- The process gets its own process group (`proc.ProcTree`, `start_new_session=True`); ffmpeg, the
  workers, the local edit and llama-server inherit it.
- The pid is stored in the job record (column `pid`) for restart clean-up.

### Status and results

The server never parses the log for progress. Each `GET /jobs/{id}` reads `out/pipeline_status.json`
(→ `stage`) and, for a `done` job, `out/result.json` (→ `result`). When the process exits:

| Condition | Job status | `error` |
|---|---|---|
| job was cancelled meanwhile | stays `cancelled` | – |
| server is shutting down | `failed` | `interrupted by server shutdown` |
| exit code 0, no timeout | `done` | – |
| timeout | `failed` | `timeout after <RT_JOB_TIMEOUT>s` (the log gets `[timeout after Ns]`) |
| any other exit code | `failed` | last 3 log lines joined with ` | ` |
| the pipeline cannot be started (`OSError`) | `failed` | `cannot start pipeline: ...` |
| unexpected server error in the worker | `failed` | `server error: <type>: <message>` (the queue keeps going) |

`returncode` is stored but not part of the public job view.

### Cancel, timeout, shutdown

- **Terminate** = SIGTERM to the process group (the pipeline's handler raises
  `SystemExit(143)`, runs its cleanup and writes `failed` to `pipeline_status.json`).
- **Kill** = SIGKILL to the group, `KILL_GRACE_S` = 15 s after terminate if the pipeline is
  still running.
- After the pipeline exits, `ProcTree.close()` kills the group, so no leftover (ffmpeg, worker, llama-server) survives.
- Cancel (`DELETE /jobs/{id}`): the record becomes `cancelled` first, then the running pipeline is
  terminated. A queued job simply never starts.
- Timeout: `RT_JOB_TIMEOUT` seconds after the start.
- Shutdown (SIGTERM to the server, service stop): uvicorn runs the lifespan exit →
  `Worker.shutdown()` stops taking jobs, terminates the running pipeline and waits up to 20 s.
  The service managers allow 40 s before killing the server (`ExitTimeOut` / `TimeoutStopSec`).

### Restart

At start-up `JobStore` looks at jobs still marked `running` with a stored pid. If that pid's command
line still contains the pipeline command (`ps -o command=`; this protects against pid reuse after a
reboot), the old process group is killed (SIGKILL). All such jobs become `failed` with `interrupted by
server restart`. Queued jobs stay queued and run after the restart. A failed or cancelled job can
be re-queued with `POST /jobs/{id}/rerun`.

### Other calls into the pipeline

| Server function | Command | Timeout | Notes |
|---|---|---|---|
| `GET /health` → `pipeline` | `RT_TRANSCRIBE_CMD --platform-info` | 120 s | a success is cached for the life of the server process; an error is retried after 30 s (`PLATFORM_ERROR_TTL`), so a repaired pipeline shows up without a restart |
| `POST /jobs/{id}/edits` | `RT_APPLY_CMD <out> <out>/agent_edits_NNN.json` | 120 s | 503 if it cannot run, 422 with the stderr tail if it exits non-zero |

## HTTP API

Base URL `http://127.0.0.1:8765`. JSON unless noted. Interactive docs at `/docs`, schema at
`/openapi.json`. Errors are `{"detail": "..."}`; pydantic validation errors (422) have a list of
`{loc, msg, type}` in `detail`.

### Authentication and request guard

The ASGI `Guard` wraps the whole app (REST, `/docs`, `/openapi.json` and the mounted `/mcp/`):

1. `Host` (port stripped) must be `127.0.0.1`, `localhost`, `[::1]`, the bound host when it is a
   specific address, or in `RT_ALLOWED_HOSTS` (`*` disables the check) → else **421** `Host not allowed`.
2. An `Origin` header must name an allowed host, and `Origin: null` is always refused → else
   **403** `cross-origin request refused`.
3. If `RT_API_KEY` is set, every path except `/health` needs `Authorization: Bearer <key>` or
   `X-API-Key: <key>` → else **401** `invalid or missing API key` (with `WWW-Authenticate: Bearer`).

### Endpoints

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `GET /health` | – | `{"status": "ok", "version", "pipeline": <describe(full=True)> \| {"error"}, "queued": <count>, "running": <job id> \| null, "auth": <bool>}` | – |
| `POST /jobs` | multipart: `file` (the recording), `options` (JSON string, default `{}`), `terms`? (a [terms file](#terms-file); instead of `options.terms`) | 201, job | 422 bad options / empty file / bad terms; 400 / 507 (disk full) cannot store the upload |
| `POST /jobs/from-path` | `{"path": "/abs/file", "terms_path"?: "/abs/terms.txt", "options": {...}}`: paths on the server machine, or client paths covered by `RT_PATH_MAP` (`terms_path` is checked like `path`) | 201, job | 422 relative path, bad terms; 403 outside `RT_ALLOWED_DIRS`; 404 not a file. 403/404 name the (mapped) path, say the file must exist on the server machine and suggest multipart `POST /jobs` or `RT_PATH_MAP` |
| `GET /jobs?limit=50` | `limit` 1–500 | `[job]`, newest first | 422 |
| `GET /jobs/{id}` | – | job | 404 |
| `DELETE /jobs/{id}?purge=false` | – | cancels a queued/running job; returns the job (a finished job unchanged). `purge=true`: cancel, wait until the pipeline is gone, delete the job folder and record → `{"id", "purged": true}` | 404; 409 `job is still stopping, retry` |
| `POST /jobs/{id}/rerun` | `{"prompt"?: str ≤ 2000, "terms"?: str, "terms_path"?: str, "options"?: {...}}` | job, re-queued at the back | 404; 409 while queued/running; 422 |
| `GET /jobs/{id}/transcript?format=json\|md\|txt\|srt&raw=false` | – | `json`: the object; others: `text/plain`. `raw=true`: `transcript_raw.json` (or `transcript.json` if nothing was applied yet), always JSON | 404; 409 unless `done` |
| `GET /jobs/{id}/edit-request` | – | `{"request": <edit_request.json with "apply": "POST /jobs/<id>/edits with the JSON array">, "rules": <edit_rules.md>, "input_tsv": <edit_input.tsv>, "low_confidence": <edit_confidence.tsv or "">, "terms": <edit_terms.txt or "">, "unclear": <edit_unclear.tsv or "">}` | 404; 409 unless `done` |
| `POST /jobs/{id}/edits` | JSON array of 1–5000 `{"i": int ≥ 0, "text"?: str, "lang"?: "uk"\|"ru"\|"en"}` (no other keys; `text` and/or `lang` required) | `{"applied", "batch": "agent_edits_NNN.json", "utterances", "message"}` | 404; 409 unless `done`; 422 validation or `rt-apply-edits` error (nothing applied); 503 apply command could not run |
| `GET /jobs/{id}/files` | – | `[{"name", "bytes"}]` of `out/` | 404 |
| `GET /jobs/{id}/files/{name}` | – | the file | 404 (also for anything outside `out/`) |
| `GET /jobs/{id}/log?tail=80` | `tail` 1–5000 | `text/plain`, last lines of `pipeline.log` (empty if none) | 404 |
| `/mcp/` | MCP streamable HTTP | see [MCP tools](#mcp-tools) | – |

### Path mapping (`RT_PATH_MAP`)

For clients that see the files under other paths than the server (server in a container, client
on the host). Syntax, entries separated by `;`, each split at its first `=`:

```
RT_PATH_MAP="/Users/me/rt-work=/work;/Users/me/Downloads=/downloads"
```

- Both sides are absolute POSIX paths without `..`; `/` itself cannot be mapped; a client prefix
  may appear once. A malformed value stops the server at start-up (`rt-server: RT_PATH_MAP entry …`).
- The client path is normalized lexically (`//`, `.`, `..`), then the **longest** client prefix
  that matches on whole path components is replaced: `/Users/me/rt-work` maps
  `/Users/me/rt-work/a.wav`, not `/Users/me/rt-workshop/a.wav`; `/Users/me/rt-work/../x` becomes
  `/Users/me/x` first and is not mapped. Matching is case-sensitive.
- A path no entry matches is used as given, so server paths (`/work/a.wav`) keep working.
- The mapped path then goes through the unchanged checks: absolute, `resolve()` (symlinks
  followed), inside `RT_ALLOWED_DIRS`, an existing file. A map cannot widen what the server reads.
- Applies to `POST /jobs/from-path` and so to MCP `transcribe_file`. Server paths in responses are
  mapped back to the client's view: `source` of `transcript` JSON (current and raw), the `message`
  of `POST /edits`, the job `error`, and `GET /jobs/{id}/log`.

`POST /edits` takes a per-job lock: batches for one job are applied one at a time (a rerun takes
the same lock while it renames files). Edit entries mean the same as in `rt-apply-edits`: `text`
replaces the line (`""` removes it); an entry without `text` only changes `lang`; an entry with
neither is 422 (`an edit needs 'text' ... and/or 'lang'`).

### Job object

```json
{
  "id": "3f2a9c1b7d4e", "status": "done",
  "created": 1765000000.0, "started": 1765000001.2, "finished": 1765000095.0,
  "input_name": "call.mov", "options": {"mode": "headless", "speakers": 2}, "error": null,
  "stage": {"stage": "done", "time": 1765000095.0, "seconds": 93.4},
  "result": {"mode": "headless", "edited_by": null, "seconds": 93.4, "files": ["..."],
             "local_edit_failed": false, "platform": "mac", "asr_model": "hybrid"},
  "agent_edited": false
}
```
- `id`: 12 hex characters. `status`: `queued`, `running`, `done`, `failed`, `cancelled`. Times are
  Unix seconds.
- `stage`: the content of `pipeline_status.json`, when present (a rerun removes the old one).
- `result` and `agent_edited` (`agent_edits.json` exists) only for `done` jobs.
- `queue_position` (number of queued jobs ahead) only for `queued` jobs.
- `terms`: how many terms the job runs with, only when it has a terms file (never their text).

### Options (`JobOptions`, unknown keys → 422)

| Option | Type / values | CLI flag |
|---|---|---|
| `mode` | `headless` (default) \| `model` | `--mode` |
| `llm` | string | `--llm` |
| `speakers`, `min_speakers`, `max_speakers` | int 1–20 | `--speakers` … |
| `lang` | `uk` \| `ru` \| `en` | `--lang` |
| `langs` | comma list of `uk`, `ru`, `en` | `--langs` |
| `prompt` | string ≤ 2000 | `--prompt` |
| `terms` | the text of a [terms file](#terms-file): UTF-8, ≤ 64 KB, ≤ 5000 lines of ≤ 500 characters, no control characters | `--terms <job>/terms.txt`; not kept in `options` |
| `model` | string | `--model` |
| `preproc` | `none` \| `norm` \| `speech` \| `denoise` \| `nlm` | `--preproc` |
| `no_diarize`, `no_mp3`, `overlap`, `debug` | bool | `--no-diarize`, … |

An unknown `llm` / `model` passes validation but makes the job fail in the pipeline (only pinned
models are loaded). The API cannot set `--pad`, `--beams`, `--min-turn`, `--no-context`,
`--device`, `--keep-wav` or `--prompt-file`.

### Rerun semantics

`POST /jobs/{id}/rerun` keeps the input and the output folder:
1. Options: the job's stored options, updated with only the fields sent in `options`
   (`exclude_unset`, so `"mode": "headless"` can switch a model-mode job back); `prompt` from the
   body replaces the hint; `no_mp3` is forced to `true` (the mp3 exists). Terms: the job keeps its
   `terms.txt` unless `terms` (or `options.terms`) or `terms_path` is sent; `"terms": ""` removes them.
2. Under the job's edit lock: every `agent_edits*.json` is renamed to `prev<G>_agent_edits*.json`
   (`G` = 1 + number of existing `prev*_agent_edits.json`), `transcript_raw.json` →
   `transcript_raw.prev.json`, and `pipeline_status.json` is deleted.
3. The record is reset (`queued`, new `queued_at`, no error/start/finish) and goes to the back of
   the queue.

The pipeline then reuses the diarization cache (same audio and speaker options), so only the ASR
and later stages run again; it first deletes the old `result.json`, `word_confidence.json`,
`edits_local.json`, `edits_local_pairs.json` and `local_edit_log.json`.

## Public API (recorder extension, bot, front)

Design: [design/recorder-extension.md](design/recorder-extension.md). These routes are the only
ones meant to be reachable from the internet, through a TLS reverse proxy (Caddy) that forwards
just them; the server itself stays on `127.0.0.1` and `RT_ALLOWED_HOSTS` gets the public name.

**Who may call what** (enforced by the request guard):

| Request | `/auth/login`, `/auth/refresh` | `/me`, `/auth/logout`, `/recordings*` | everything else (`/jobs*`, `/mcp/`, `/docs`) |
|---|---|---|---|
| through a proxy (`X-Forwarded-*`, `Forwarded`, `Via`, `X-Real-IP` or `CF-Connecting-IP` present) | open | user session token | `404` |
| local | open | user token, or the admin key (`RT_API_KEY`; none set = local admin) | admin key as before |

Browser-extension origins (`chrome-extension://…`, `moz-extension://…`) are accepted on the
public routes only, and always need a user token (an extension is never the local admin); no
cookies are used. Request bodies of these routes: ≤ 64 KB, packets ≤ 2 MB → else `413`.

**Users** are managed on the server machine: `rt-server users add NAME [--admin]`,
`users passwd NAME` (also logs the user out everywhere), `users disable|enable NAME`,
`users list`. `passwd` and `enable` also lift a login lock. The command uses the same `RT_DATA_DIR`
as the service: set it if the service has a custom one. Passwords: 12–256 characters, stored as scrypt hashes in `users.sqlite` (mode 600).

**Sessions:** `POST /auth/login {"user", "password"}` → `{"access_token" (30 min),
"refresh_token" (30 days), "expires_in"}`. `POST /auth/refresh {"refresh_token"}` returns a new
pair and spends the old refresh token. Presenting a spent one again within 60 s (the answer was
lost, or two requests refreshed at once) returns another pair; later it revokes every session of
that user. `POST /auth/logout` ends the whole login it belongs to, `?all=true` all of the user's.
Only SHA-256 hashes of tokens are stored. 5 failed logins for a name in 15 min lock it for 15 min
(doubling on repeats, at most 4 h; existing sessions keep working), also for names that do not
exist; 20 failures from one client address (IPv6: /64) in 15 min → `429` as well. `503` = too
many logins at once, retry.

**Recordings:**

| Method | Path | |
|---|---|---|
| `POST` | `/recordings` | `{"platform": "meet"\|"zoom"\|"other", "meeting_id"?, "client"?, "options"?: {mode, langs, lang, speakers, terms}}` → `201` recording |
| `PUT` | `/recordings/{id}/chunks/{seq}` | raw bytes of WebM packet `seq` (0-based; ≤ 2 MB; a repeated `seq` replaces) → `204` |
| `POST` | `/recordings/{id}/finish` | `{"chunks": N, "reason"?: "user"\|"call_end"\|"limit"\|"tab_closed", "audio"?: {remote, mic, webaudio}}` → `202`; packets still missing are waited for 10 min; the reason comes back as `end_reason` |
| `GET` | `/recordings?limit=50` (`&all=true` for admins) · `/recordings/{id}` | `{id, platform, meeting_id, status, duration, warnings, error, job_id, expires_at, …}` |
| `GET` | `/recordings/{id}/transcript?format=md\|txt\|srt\|json` | `409` until the job (and the edit, with `RT_EDITORS`) is done |
| `POST` | `/recordings/{id}/retry` | after `edit_failed`: edit the text again, nothing is recognised anew; otherwise `409` |
| `GET` | `/recordings/{id}/audio` | the assembled WebM |
| `DELETE` | `/recordings/{id}` | cancel the job if needed, delete audio, job and record |
| `GET` · `PATCH` | `/me` | `{user, role, settings: {mode, langs, terms, …}, limits}`; `PATCH {mode?, langs?, terms?}`: `terms` = name of the default terms list (`""` = none; an unknown name → `422`) |
| `GET` | `/me/terms` | the user's terms lists: `[{name, terms, bytes, updated, default}]` (`terms` = how many) |
| `GET` · `PUT` · `DELETE` | `/me/terms/{name}` | one list as `text/plain`, a [terms file](#terms-file). `PUT` creates or replaces it → the list's entry; ≤ 64 KB (`413`), UTF-8 and the line limits of `options.terms` (`422`), ≤ 20 lists (`409`). Name: 1–40 letters (any script), digits, spaces, `. + - _` (URL-encoded). Deleting the default list leaves no default. `404` for a name the user does not have |

**Terms lists** are private: only their user sees or picks them (an admin neither, the bot's owner
neither), and the server never logs their text. A recording takes the list named in
`options.terms` of `POST /recordings` (`""` = none; unknown → `422`), else the user's default list
at that moment, else the server's terms (`RT_DEFAULT_TERMS`); the recording shows the list's name
as `terms` (`""`: none, `null`: the server's terms). Bot uploads choose the same way (`X-RT-Terms`),
and so do `/jobs` without `options.terms`, a `terms` file or `terms_path`. At assembly the list's current text is
copied into the job (a list deleted by then: no terms). Later changes of the list do not reach a
job that exists; the job's own copy goes when the job does. On a server whose pipeline hears
Russian with GigaAM (Linux, Modal) `prompt` has no effect; terms work with every model.

Status: `receiving → assembling → queued → transcribing → done | failed`; with `RT_EDITORS` also
`transcribing → editing → done | edit_failed`. Packets are joined in
order and remuxed with ffmpeg (`recording.webm`); missing packets give
`warnings: ["missing_packets:N"]`, a silent file `silent_recording`, an abandoned one (no packet
for 6 h, assembled as is) `not_finished_by_client`. Such a recording still takes late packets and a
`finish`: it goes back to `receiving`, its job is dropped and the whole audio is transcribed again.
Audio beyond 2 hours is cut (`cut_at_limit`). `no_remote_audio`: the client caught only the user's own
microphone (`audio` in `finish`). Only WebM is accepted. `error` is a short text
for users; the pipeline's own message is shown to admins only. A job cancelled by the admin gives
`cancelled`, a job purged by the admin `failed`. The job runs with the user's
settings plus the recording's options and carries `user`. Limits: 3 recordings in progress per
user (those without a packet for 10 min do not count), ≤ 4000 packets, ≤ 400 MB and ≤ 2 h per
recording, `client` ≤ 2000 characters; `507` when less than 2 GB of disk is free. `5xx` and `429`
are temporary: keep the packet and retry. Another user's recording answers `404`.

**Webhooks** (`RT_NOTIFY_URL`): JSON POST per event — `recording_started`, `recording_ready`
(assembled and queued; `warnings`), `silent_recording`, `transcript_ready` (with `RT_EDITORS`: after the edit), `edit_failed`, `failed` (`stage`:
`assembly` | `transcription`, `error`). Body: `{event, at, recording_id, user, platform, duration,
job_id, ...}`, never transcript text. With `RT_NOTIFY_SECRET`: `X-RT-Timestamp: <unix s>` and
`X-RT-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>">`; reject old timestamps.
Delivery: background, 3 attempts (0, 10, 60 s); undelivered events are lost (also on restart),
so poll `GET /recordings` as well.

## MCP tools

The same tool set (`server/src/rt_server/mcp_tools.py`, server name `rt-transcriptor`) is served:
- over **streamable HTTP** at `http://127.0.0.1:8765/mcp/`, mounted in `rt-server` (disable with
  `rt-server --no-mcp`), behind the same Guard (API key, Host, Origin);
- over **stdio** by `rt-mcp` (`server/.venv/bin/rt-mcp`), a separate process that needs the server
  running.

Mounted in rt-server the tools call the server's job operations directly (`service.Jobs`). `rt-mcp`
calls the REST API (`httpx`, timeout 120 s per request) at `RT_SERVER_URL`, with
`Authorization: Bearer $RT_API_KEY` when the key is set in *its* environment, so the MCP client
must pass `RT_API_KEY` (e.g. `claude mcp add -e RT_API_KEY=…`). Results and error texts are the
same either way.

Every tool has annotations (`readOnlyHint` for the reading ones, `destructiveHint` for `rerun`,
`rerun_with_hint` and `cancel_job`) and an output schema: results come as structured content (a
list as `{"result": [...]}`) and as JSON text. Jobs have the fields of `GET /jobs/{id}`.

| Tool | Arguments | What it does (`rt-mcp`: HTTP call) |
|---|---|---|
| `platform_info` | – | `GET /health` |
| `transcribe_file` | `path`, `mode` = `headless`, `speakers`?, `lang`?, `prompt`?, `llm`?, `no_diarize` = false, `terms`? (text), `terms_path`? | `POST /jobs/from-path` with `{"path", "terms_path"?, "options": {...}}` (null / false values left out) |
| `job_status` | `job_id` | `GET /jobs/{id}` |
| `wait_for_job` | `job_id`, `timeout_seconds` = 600 (clamped 1–1800) | `GET /jobs/{id}` every 3 s until `done`/`failed`/`cancelled` or the timeout; returns the last job. Sends MCP progress on every change: stage number of 7 (queued, extract, preprocess, diarize, asr, outputs, local_edit, done) and a message (`queued, 2 job(s) ahead`, `asr (120 speaker turns)`) |
| `list_jobs` | `limit` = 20 (clamped 1–500) | `GET /jobs?limit=` |
| `get_transcript` | `job_id`, `format` = `md`, `raw` = false, `offset` = 0, `limit`? | one page of whole utterances: `GET /jobs/{id}/transcript?page=true&offset=&limit=`. Returns `{job_id, format, raw, total, offset, count, next_offset, text}` (md/txt/srt; the first md page starts with the title) or `{…, meta, utterances}` (json, and always for `raw`). Without `limit`: as many utterances as fit in ~40 000 characters (at least one). `next_offset` is null on the last page |
| `get_edit_request` | `job_id` | `GET /jobs/{id}/edit-request` |
| `apply_edits` | `job_id`, `edits` (list of `{i, text?, lang?}`; without `text` only `lang` changes) | `POST /jobs/{id}/edits` |
| `rerun` | `job_id`, `terms`?, `terms_path`?, `prompt`?, `options`? (at least one; `options` = fields of the job options to change) | `POST /jobs/{id}/rerun` with those fields; without new terms the job keeps its own |
| `rerun_with_hint` | `job_id`, `prompt`?, `terms`?, `terms_path`? | old name of `rerun` without `options`, kept for older agents |
| `cancel_job` | `job_id` | `DELETE /jobs/{id}` (never purges) |

Resource template `rt://jobs/{job_id}/transcript.md`: the whole current markdown transcript of a
finished job. Prompt `transcribe_and_read(path, speakers?, context?)`: the workflow for one recording.

- `job_id` must match `[0-9a-f]{12}`, otherwise the tool fails before any request.
- Errors are MCP tool errors with the text `Error executing tool <name>: HTTP <status>: <detail>`
  (the prefix comes from the MCP SDK), or `…: rt-server not reachable
  at <url>: <error>` when the connection fails (`rt-mcp` only).
- Validation errors read `HTTP 422: <field>: <message>; …` on both transports.
- Not available over MCP: uploads, other options of a new job (`langs`, `model`, `preproc`,
  `overlap`, `no_mp3`, `debug`, speaker ranges; `rerun` takes them in `options`), logs, file
  listing/download, purge.
- The server's MCP instructions repeat the workflow: `transcribe_file → wait_for_job →
  get_edit_request, post-edit, apply_edits → get_transcript` page by page.

- `transcribe_file` takes a path **on the server machine** (or a client path covered by the
  server's `RT_PATH_MAP`); its description says so, and that files elsewhere go through HTTP
  multipart `POST /jobs`.

Registration in Claude Code: the installers' `--mcp` run
`claude mcp add --scope user rt-transcriptor [-e RT_API_KEY=…] -- <repo>/server/.venv/bin/rt-mcp`.
For a container see [Running in a container](#running-in-a-container). The HTTP transport can be registered instead with
`claude mcp add --transport http rt-transcriptor http://127.0.0.1:8765/mcp/` (plus
`--header "Authorization: Bearer …"` when a key is set).

## MCP login

With `RT_PUBLIC_URL` set, a person connects an agent with the account from the Telegram bot
(`server/src/rt_server/oauth.py`; design: [mcp.md](design/mcp.md), section 4). The server is
the OAuth 2.1 authorization server and the protected resource; the protocol routes come from the
MCP SDK, the state is in `users.sqlite`.

| Route | What |
|---|---|
| `GET /.well-known/oauth-protected-resource/mcp/` (also without `/mcp/`) | resource `RT_PUBLIC_URL/mcp/`, authorization server `RT_PUBLIC_URL`, scope `rt` |
| `GET /.well-known/oauth-authorization-server` | the endpoints below; PKCE `S256` |
| `POST /register` | dynamic client registration (RFC 7591). Redirect URIs: loopback `http` or `RT_OAUTH_REDIRECTS`, others → 400. 20 per client address per hour (429); at most 1000 clients, those that never log in are removed after a day |
| `GET /authorize` | checks the client and its redirect URI, sends the browser to `/oauth/login?req=…` (valid 10 min, once) |
| `GET/POST /oauth/login` | the login page: email and password from the bot, «Дозволити доступ» / «Скасувати». The password check is `/auth/login`'s, with its lockouts. Allowed → 303 to the redirect URI with `code` (5 min, once) and `state`; cancelled → `error=access_denied`. `frame-ancestors 'none'`, `no-store` |
| `POST /token` | `authorization_code` (+ `code_verifier`) or `refresh_token` → `{access_token, refresh_token, expires_in: 1800, token_type: Bearer, scope: rt}`; refresh rotates, a reused refresh token ends the person's sessions (as `/auth/refresh`) |
| `POST /revoke` | ends the login (session family) of the token |

- The tokens are sessions of kind `mcp`: they work only on `/mcp/`; the extension's and the bot's
  tokens do not work there, and agents' tokens do not work on `/me`, `/recordings` or
  `/auth/refresh`. A new password, a disabled or deleted account ends them.
- `/mcp/` without a valid token: 401 with
  `WWW-Authenticate: Bearer resource_metadata="RT_PUBLIC_URL/.well-known/oauth-protected-resource/mcp/"`.
  Not through the proxy the local admin still gets in with `RT_API_KEY` (or without a key when
  none is set).
- The tools act as the caller: `whoami` → `{user, role, jobs_tools}`. A person's agent sees the
  short `platform_info` and no `/jobs` tools (403); the person's own tools come with M4.
- The bot: `GET /bot/agents` → `{agents: [{id, client, connected, used}], mcp_url}`,
  `DELETE /bot/agents/{id}`, `DELETE /bot/agents` (all); «Акаунт → Підключені агенти».

## Running in a container

The Linux image (`docker/`) runs the same server. Contract between the image and clients:

| Item | Value |
|---|---|
| compose service / container name | `rt` / `rt-transcriptor` |
| volumes | `/models` (model caches), `/data` = `RT_DATA_DIR`, `/work` = `RT_ALLOWED_DIRS` |
| port | `127.0.0.1:8765` on the host only |

- **Bind and API key.** `rt-server` refuses a non-loopback bind (`0.0.0.0`, a LAN address) without
  `RT_API_KEY`, also in a container. The image keeps the server on `127.0.0.1:8765` inside the
  container, `socat TCP-LISTEN:8766,fork,reuseaddr TCP:127.0.0.1:8765` forwards it, and compose
  publishes it on the host loopback only (`ports: ["127.0.0.1:8765:8766"]`). No key is needed and
  nothing is exposed to the LAN; requests arrive with `Host: 127.0.0.1:8765`, which the Guard accepts.
  Publishing on another interface needs `RT_API_KEY` (and `RT_ALLOWED_HOSTS` for its host name).
- **Files.** The server only reads files it can see: put recordings into the host folder mounted
  at `/work` and pass `/work/...` paths, or set `RT_PATH_MAP` so host paths work as they are
  (`RT_PATH_MAP=/Users/me/rt-work=/work`). Anything else goes through multipart `POST /jobs`.
- **MCP over HTTP** (preferred): `claude mcp add --transport http rt-transcriptor
  http://127.0.0.1:8765/mcp/`.
- **MCP over stdio**: `docker exec -i rt-transcriptor rt-mcp` as the command
  (`claude mcp add --scope user rt-transcriptor -- docker exec -i rt-transcriptor rt-mcp`); `rt-mcp`
  runs inside the container and calls `http://127.0.0.1:8765` there. Pass `-e RT_API_KEY=…` to
  `docker exec` when a key is set.
- Results: `GET /jobs/{id}/transcript` and `/files/{name}` over HTTP (or the MCP tools); the job
  folders live in the `/data` volume.

## Skill ↔ server

`skill/rt-transcriptor/SKILL.md` tells the agent to work in this order (MCP tool names; the HTTP
equivalents are in the tables above):

1. **Service check**: `curl -s http://127.0.0.1:8765/health`. `pipeline.error` → reinstall; connection refused → start the installed
   service (never a second server by hand); `auth: true` → send the key from the environment.
2. **Transcribe**: `transcribe_file(path, mode="headless", speakers=N?)` → `wait_for_job(id)`
   (repeat while still `queued`/`running`). Paths must be absolute, on the server machine (container: `/work/...` or mapped by
   `RT_PATH_MAP`) and inside `RT_ALLOWED_DIRS`.
3. **Hint pass, only if some line of `get_edit_request(id).input_tsv` has `ru` in its language
   column**: the agent writes one ≤ 60-word hint following `references/hint.md` (same text as
   `pipeline/src/rt_pipeline/prompts/glossary.md`), in Russian, with names and terms, then
   `rerun_with_hint(id, hint)` → `wait_for_job`. Always before any edit (a rerun sets edits aside).
4. **Post-edit**: `get_edit_request(id)` → follow `rules`, edit `input_tsv` lines, look at
   `low_confidence` first → `apply_edits(id, [{"i", "text", "lang"?}])` with changed lines only, one
   call per ~60 lines; indices stay raw; a call is all-or-nothing; re-sending an index replaces
   that line.
5. **Speakers**: rename `Спікер N` only in the delivered copy, never in the job folder.
6. **Deliver**: `get_transcript(id, "md")` (or another format), save where the user wants; offer
   `DELETE /jobs/{id}?purge=true` for sensitive recordings.

Model mode: `transcribe_file(path, mode="model")`; the result is already locally edited
(`get_edit_request().request.state`); the agent may still do step 4 when it is allowed to see the
text. For confidential recordings the agent uses model mode and does not post-edit.
