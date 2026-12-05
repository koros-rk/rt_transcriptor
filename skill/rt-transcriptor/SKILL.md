---
name: rt-transcriptor
description: Transcribe recorded calls, meetings, interviews or videos (.mov, .mp4, .mp3, .m4a, .wav) into a speaker-separated, readable transcript with the local rt-transcriptor service (Ukrainian / Russian / English, mixed with English IT terms; runs on this Mac). Covers deploying the service, talking to it over MCP or HTTP, the headless mode (you do the final readable post-edit) and the local-model mode, and what the outputs are. Use when the user asks to transcribe, розшифрувати, зробити транскрипцію/стенограму of a recording, or to set up / debug the transcription service.
---

# rt-transcriptor

A local transcription service in three layers (repo: `~/Documents/rt_transcriptor`):

| Layer | What | Where |
|---|---|---|
| pipeline backend | `rt-transcribe`: ffmpeg → pyannote diarization → per-turn language-ID → Parakeet UK (uk/en) + Whisper (ru) → transcript; finishing modes `headless` / `model` | `pipeline/` |
| communication backend | `rt-server`: HTTP API + job queue (one job at a time), MCP at `/mcp/`; `rt-mcp`: the same MCP tools over stdio | `server/` |
| skill | this guide | `skill/rt-transcriptor/` |

Audio never leaves the machine. In headless mode the transcript text is post-edited by you
(the agent); in model mode a local LLM does a small safe pass first.

## 1. Make sure the service runs

```bash
curl -s http://127.0.0.1:8765/health
```

- `{"status": "ok", "pipeline": {"platform": "mac", ...}}` → ready.
- Connection refused → start it: `~/Documents/rt_transcriptor/server/.venv/bin/rt-server`
  (run in the background), or install it as a login service: `scripts/install.sh --launchd`.
- `.venv` missing → deploy first: `cd ~/Documents/rt_transcriptor && scripts/install.sh --prefetch`
  (needs `uv`, `ffmpeg`, and a Hugging Face token with the pyannote community-1 terms accepted,
  in `HF_TRANSCRIPTION_TOKEN` (~/.zshrc) or via `uvx hf auth login`). Details: `references/deploy.md`.
- `"auth": true` in /health → send `Authorization: Bearer $RT_API_KEY` on every HTTP call.

## 2. Talk to it

Prefer the MCP tools when they are available (server name `rt-transcriptor`):
`transcribe_file`, `wait_for_job`, `job_status`, `get_edit_request`, `apply_edits`,
`get_transcript`, `rerun_with_hint`, `list_jobs`, `cancel_job`, `platform_info`.
Register once if missing: `claude mcp add --scope user rt-transcriptor -- ~/Documents/rt_transcriptor/server/.venv/bin/rt-mcp`
(or the HTTP transport: `claude mcp add --transport http rt-transcriptor http://127.0.0.1:8765/mcp/`).

Without MCP use HTTP (`references/api.md`), e.g.
```bash
curl -s -X POST http://127.0.0.1:8765/jobs/from-path -H 'content-type: application/json' \
  -d '{"path": "/Users/me/Desktop/call.mov", "options": {"mode": "headless", "speakers": 2}}'
```
Files are referenced by absolute path on this machine (must be under the home folder); for a
remote client upload with `POST /jobs` (multipart).

## 3. Workflow — headless (default, best quality)

1. **Context.** Note what the user told you: participants' names, company, product, topic,
   number of speakers (→ `speakers`). Don't ask if they gave nothing.
2. **Transcribe.** `transcribe_file(path, mode="headless", speakers=N?)` → `wait_for_job(id)`.
   Speed on an M5: ~10× realtime (15-min call ≈ 1.5–2 min; first run downloads ~4 GB of models).
   If it returns still `running`, call `wait_for_job` again; tell the user it is in progress.
3. **Hint pass — only if there are Russian turns** (`get_transcript(id, "json")`, any utterance
   with `"lang"` containing `ru`). Write a hint following `references/hint.md` (names/terms from
   the draft + step 1) and call `rerun_with_hint(id, hint)` → `wait_for_job`. Only Whisper
   (Russian) turns use it; diarization is cached so it is fast. Skip otherwise.
4. **Post-edit (the readable transcript).** `get_edit_request(id)` returns
   - `rules` — follow them exactly (fix clear ASR errors from context; remove fillers, false
     starts, repetitions, pure backchannels; never paraphrase or translate; keep the speaker's
     surzhyk; never invent names — leave a garbled name rather than guess);
   - `input_tsv` — `index<TAB>speaker<TAB>lang<TAB>text`, index = raw utterance index.
   Read the whole conversation first, then send only changed lines:
   `apply_edits(id, [{"i": 12, "text": "..."}, {"i": 30, "text": ""}, {"i": 41, "text": "...", "lang": "uk"}])`.
   Long transcripts: one `apply_edits` call per ~60-line chunk (indices stay raw).
   Measured blind on the eval set: 13.4 → 8.2 % word errors; real interview 21.5 → 14.7 %.
5. **Speakers.** Labels are `Спікер 1/2…` by first appearance. If identities are clear (names in
   the talk, or the user said who was there), offer to rename — do it last, after all edits, by
   editing the downloaded files consistently.
6. **Deliver.** `get_transcript(id, "md")` (or txt/srt/json). Tell the user where the files are:
   `GET /jobs/{id}/files` lists them; they live in `~/.local/share/rt-transcriptor/jobs/<id>/out/`.
   Offer a summary/action items only if asked; write in the user's language.

## 4. Model mode (no agent / offline)

`transcribe_file(path, mode="model", llm="qwen3.5-9b")`: after ASR a local LLM (default
Qwen3.5 9B, 4-bit MLX, ~6 GB) proposes find→replace fixes that a guard checks (no translation,
no paraphrase). Safe but small gain (13.1 → 12.8 %), ~5 min per hour of speech. The edit
request then says `state: already post-edited by local model …`; you can still do step 4 on
top (recommended when an agent is available). Other `llm` values: `qwen3.5-4b`, `gemma3-12b`,
`qwen3-14b` (see `platform_info`). If the local model fails the job still succeeds with the raw
transcript (`result.local_edit_failed: true`).

## 5. Outputs

`references/outputs.md` has the full schema. In short, per job:
`transcript.{md,txt,srt,json}` (current version), `transcript_raw.json` (untouched ASR, once
any edit was applied), `<name>.mp3`, `edit_request.json` + `edit_input.tsv` + `edit_rules.md`
(headless hand-off), `edits_local*.json` + `local_edit_log.json` (model mode),
`agent_edits*.json` (your edits), `result.json` (manifest), `pipeline_status.json` (stage).
`transcript.json`: `{source, asr_model, lang, speakers, duration_sec, edited?, utterances:[{speaker, start, end, lang, text, orig_i?}]}`.

## 6. Options (transcribe_file / HTTP `options`)

`mode` headless|model · `speakers` / `min_speakers` / `max_speakers` · `lang` uk|ru|en (force one
language; default per-turn detection) · `langs` (allowed set, default `uk,ru,en`) · `prompt`
(hint) · `llm` · `no_diarize` (one speaker) · `preproc` none|norm|speech|denoise|nlm (default
norm) · `model` (ASR backend; default hybrid — other values are for experiments only).

## 7. Limits and troubleshooting

- Heavy crosstalk in meetings stays the weakest case (~25 % errors on English AMI meetings).
- Short replies (< 0.5 s, "угу") are dropped by design.
- `failed` job → `GET /jobs/{id}/log` (or `job_status().error`). "No Hugging Face token" → see
  deploy; "No audio track" → the file has no audio stream.
- Only Apple Silicon macOS is implemented; Linux/Windows are stubs (`platform_info().implemented`).
- Quality numbers: `~/Documents/rt_transcriptor/README.md`.
