---
name: rt-transcriptor
description: Transcribe recorded calls, meetings, interviews, podcasts or videos (.mov, .mp4, .mkv, .webm, .mp3, .m4a, .wav, … — anything ffmpeg reads) into a speaker-separated, readable transcript (md / txt / srt subtitles / json) with the local rt-transcriptor service (Apple Silicon Mac, or Linux with an AMD/NVIDIA GPU — natively or in a Docker container) (Ukrainian / Russian / English, code-switching, English IT terms). Covers installing and running the service (macOS LaunchAgent / Linux systemd / Linux Docker container), talking to it over its HTTP API, the headless mode (you do the final readable post-edit) and the fully local model mode, outputs, and troubleshooting. Use when the user asks to transcribe, розшифрувати / транскрибувати запис, зробити транскрипцію / стенограму / субтитри, расшифровать / транскрибировать запись, or to set up / debug the transcription service. Not for text-to-speech, music, live dictation, or translating a transcript.
---

# rt-transcriptor

A local transcription service in three layers. **Repo** = two folders above this skill's real
path (`readlink ~/.claude/skills/rt-transcriptor` → `<repo>/skill/rt-transcriptor`); commands
below write it as `$RT`:
`RT=$(cd "$(readlink ~/.claude/skills/rt-transcriptor || echo ~/Documents/rt_transcriptor/skill/rt-transcriptor)/../.." && pwd)`
(the fallback is the default clone location; if neither exists, ask where the repo is).

Supported deployments: **macOS** (Apple Silicon, native, LaunchAgent), **Linux native** (systemd
user unit) and **Linux Docker** (container `rt-transcriptor` from `$RT/docker/compose.yaml`; AMD by
default, NVIDIA / CPU hosts add `-f docker/compose.nvidia.yaml` / `-f docker/compose.cpu.yaml` to
every `docker compose` command).
Windows is not supported, nor is Docker on Windows/WSL2 or Docker Desktop on a Mac (MLX does
not run in a container: on a Mac use the native service).

| Layer | What | Where |
|---|---|---|
| pipeline backend | `rt-transcribe`: ffmpeg → pyannote diarization → per-turn language-ID → Parakeet UK (uk/en) + Whisper (ru) → transcript; finishing modes `headless` / `model` | `$RT/pipeline/` |
| communication backend | `rt-server`: HTTP API + job queue (one job at a time) | `$RT/server/` |
| skill | this guide | `$RT/skill/rt-transcriptor/` |

**What leaves the machine.** Audio and ASR never do, unless `/health` shows `"platform": "modal"`:
then the audio is processed on a Modal GPU (tell the user before sending a confidential recording;
model mode is not available there). In **headless** mode *you* post-edit, so
the transcript text (and any names/context the user gave) is sent to your model provider like
any other text in this conversation. If the user says the recording is confidential / must
stay offline, use **model** mode and deliver its result without your own post-edit (§4).

## 1. Make sure the service runs

```bash
curl -s http://127.0.0.1:8765/health
```

- `"status": "ok"` and `"pipeline": {"platform": "mac" | "linux", "implemented": true, ...}` → ready.
  `"pipeline": {"error": ...}` → the server runs but the pipeline env is broken/missing → deploy.
- `"auth": true` → every other HTTP call needs `-H "Authorization: Bearer $RT_API_KEY"`. Take
  the key from the environment; never print it or ask the user to paste it into chat.
- Which deployment is it? `docker ps -a --filter name=rt-transcriptor` lists a container → Docker;
  otherwise the native service of the OS.
- Connection refused → start the installed service (don't start a second server by hand), then
  read its log if it still fails — `references/services.md` has every command:
  - macOS: `launchctl kickstart -k gui/$(id -u)/com.rt-transcriptor.server` · `~/Library/Logs/rt-transcriptor.log`
  - Linux native: `systemctl --user restart rt-transcriptor` · `journalctl --user -u rt-transcriptor -n 50`
  - Linux Docker: `docker restart rt-transcriptor` (container missing: `cd "$RT" && docker compose -f docker/compose.yaml up -d`,
    plus the NVIDIA/CPU override file) · `docker logs --tail 50 rt-transcriptor` ·
    health `docker inspect -f '{{.State.Health.Status}}' rt-transcriptor`
  - nothing installed → install it (`references/deploy.md`: `install.sh --launchd`,
    `install-linux.sh --service`, or the Docker container on Linux).
- Native install with `$RT/server/.venv` or `$RT/pipeline/.venv` missing → install: `references/deploy.md`
  (needs `uv`, `ffmpeg` and a Hugging Face token with the pyannote community-1 terms accepted).

## 2. Talk to it

Over the HTTP API with `curl` (`references/api.md`; there is no local MCP server). `$U` =
`http://127.0.0.1:8765`; with `"auth": true` in `/health` add `-H "Authorization: Bearer $RT_API_KEY"`
to every call. Write JSON bodies (edits, terms) to a file in your scratch folder and send them with
`--data @file`: no shell quoting of transcript text.

| Step | Call |
|---|---|
| status, platform | `curl -s $U/health` |
| new job (file on the server machine) | `curl -s -X POST $U/jobs/from-path -H 'content-type: application/json' -d '{"path": "/abs/call.mov", "options": {"speakers": 2}}'` → `{"id": …, "status": "queued"}` |
| new job (upload) | `curl -s -X POST $U/jobs -F file=@/path/call.mp4 --form-string 'options={"speakers": 2}'` |
| status | `curl -s $U/jobs/<id>` (`status`, `stage`, `queue_position`); waiting: below |
| edit request | `curl -s $U/jobs/<id>/edit-request` → `rules`, `input_tsv`, `low_confidence`, `terms`, `unclear` |
| apply edits | `curl -s -X POST $U/jobs/<id>/edits -H 'content-type: application/json' --data @edits.json` |
| re-run ASR | `curl -s -X POST $U/jobs/<id>/rerun -H 'content-type: application/json' -d '{"prompt": "…"}'` (or `"terms"`, `"options"`) |
| transcript | `curl -s "$U/jobs/<id>/transcript?format=md" -o <name>_transcript.md` (txt / srt / json; `raw=true` = untouched ASR json) |
| log, files, cancel | `GET /jobs/<id>/log?tail=80`, `GET /jobs/<id>/files[/<name>]`, `DELETE /jobs/<id>` (`?purge=true` deletes it) |

Wait for a job (run a long wait in the background):
```bash
until curl -s "$U/jobs/$ID" | grep -Eq '"status": ?"(done|failed|cancelled)"'; do sleep 10; done
```

A failed call returns the HTTP status and `detail` (e.g. `422: edits reference indices not in
transcript_raw.json …`): fix the request rather than retrying it blindly.

**Paths are server-side.** `POST /jobs/from-path` reads the file *on the
server*: the path must be absolute and inside `RT_ALLOWED_DIRS` (native default: the home folder;
403 otherwise — e.g. `/tmp`, `/Volumes/...`: copy the file under home, upload it, or add the
folder to `RT_ALLOWED_DIRS`, `references/services.md`).
In **Docker** the server sees only the container's mounts and reads only `/work`
(`RT_ALLOWED_DIRS=/work`; on the host it is the folder `RT_WORK_DIR` in `docker/.env`): copy the
recording there and pass the container path (host `$RT_WORK_DIR/calls/a.mp4` → `/work/calls/a.mp4`).
If `docker/.env` sets `RT_PATH_MAP` (`client_prefix=server_prefix;…`, e.g. `/home/me/rt-work=/work`),
the server maps the host path itself before the `RT_ALLOWED_DIRS` check. A file outside the mounts → upload it:
`curl -s -X POST http://127.0.0.1:8765/jobs -F file=@/path/call.mp4 --form-string 'options={"speakers": 2}'`
Details: `references/services.md` "Docker: files and paths".

## 3. Workflow — headless (default, best quality)

1. **Context.** Note what the user told you: participants' names, company, product, topic,
   number of speakers (→ `speakers`). Don't ask if they gave nothing.
2. **Transcribe.** `POST /jobs/from-path` (`options`: `speakers` if known; mode headless is the default) → wait for `done`.
   Speed: Mac M5 ~10× realtime, Linux RX 7800 XT ~6–15× (15-min call ≈ 1–2 min), plus ~15–30 s
   model loading per job (the Docker container runs at native Linux speed); CPU only (no GPU
   access): roughly realtime or slower — warn the user for long files. The first run ever
   downloads ~4 GB of models unless prefetched. If it returns still
   `queued`/`running` for long, tell the user and keep waiting.
3. **Hint pass — only if Whisper does the Russian turns** (a Mac server, or `model` =
   `hybrid:turbo:parakeet-uk`; a Linux or Modal server gives Russian to GigaAM, which takes no hint →
   skip to step 4) and there are Russian turns: any row of the edit request's `input_tsv`
   whose 3rd column (`lang`) contains `ru`. Write ONE hint of ≤ 60 words following
   `references/hint.md` (it is written as a model prompt: you are that model; the "draft" is
   the `input_tsv`). Only Russian turns use it, so write it in Russian, with names/terms from
   the draft + step 1 and English terms in Latin script. Then `POST /jobs/<id>/rerun` with `{"prompt": hint}` →
   wait for `done`. Only ASR repeats (diarization is cached). It discards earlier edits, so
   always do it before step 4. No Russian turns → skip.
4. **Post-edit (the readable transcript).** `GET /jobs/<id>/edit-request` returns
   - `rules` — follow them exactly (fix clear ASR errors from context; remove fillers, false
     starts, repetitions, pure backchannels; never paraphrase or translate; keep the speaker's
     surzhyk; never invent names — leave a garbled name rather than guess);
   - `input_tsv` — `index<TAB>speaker<TAB>lang<TAB>text`, index = raw utterance index;
   - `low_confidence` — `index<TAB>word(p) …`: words the recogniser was unsure about (p < 0.8;
     ~40 % of them are wrong vs ~10 % overall). Look at these first, but change a word only when
     the context shows the error (details: §5 "Word confidence", `references/confidence.md`).

   Read the whole conversation first, then send only changed lines, each with its **full new
   text**: `POST /jobs/<id>/edits` with `[{"i": 12, "text": "..."}, {"i": 30, "text": ""}, {"i": 41, "text": "...", "lang": "uk"}]`.
   - Long transcripts: one batch per ~60 lines (or ~3000 words); indices stay raw.
   - A call is all-or-nothing (one bad index → nothing applied). `lang` accepts only
     `uk|ru|en` (not `uk+en`; omit it unless you changed the language).
   - Sending an index again replaces that line's text completely (last call wins).
   - For a long line with a few word fixes, build the full text by find→replace on the
     `input_tsv` text instead of retyping it (avoids accidental changes).
   - The edit request does not change after edits (still the raw lines, `state: raw ASR`);
     the current text is `GET /jobs/<id>/transcript?format=json` → `utterances` (`orig_i` = raw index).

   Measured blind on the eval set: 13.2 → 8.2 % word errors; real interview 21.5 → 14.7 %.
5. **Speakers.** Labels are `Спікер 1/2…` by first appearance. If identities are clear (names in
   the talk, or the user said who was there), offer to rename. There is no rename API: do it
   last, in the copy you deliver (step 6) — never in the job's `out/` folder, which the next
   edit batch / rerun regenerates. Replace exact labels, longest first (`Спікер 10` before
   `Спікер 1`), in every delivered format. A `no_diarize` job has no speaker labels in
   txt/md/srt (§6): nothing to rename.
6. **Deliver.** `curl -s "$U/jobs/<id>/transcript?format=md" -o <file>` (or txt/srt/json) gives the
   whole file at once. The job's files are in
   `~/.local/share/rt-transcriptor/jobs/<id>/out/` (native; `RT_DATA_DIR`; `GET /jobs/{id}/files`).
   In Docker they are in the container's `/data/jobs/<id>/out/`, i.e. on the host
   `$RT_DATA_DIR_HOST/jobs/<id>/out/` (`docker/.env`); simplest is to fetch them through
   `GET /jobs/{id}/transcript` / `GET /jobs/{id}/files/{name}` and write the deliverable where the user wants it.
   Save the deliverable where the user wants it (default: next to the source file, e.g.
   `<name>_transcript.md`) and tell them the path. The job folder keeps a copy of the audio
   (mp3) and texts until purged: `curl -X DELETE "http://127.0.0.1:8765/jobs/<id>?purge=true"`
   — offer it for sensitive recordings. Summary/action items only if asked; write in the
   user's language.

## 4. Model mode (fully local / no agent)

`POST /jobs/from-path` with `"options": {"mode": "model"}` (`llm` default `qwen3.5-9b`; others: `qwen3.5-4b`,
`gemma3-12b`, `qwen3-14b` on macOS only; Linux has `qwen3.5-9b` only — see `/health` → `pipeline.llms`). After ASR a local LLM
proposes find→replace fixes that a guard checks (no translation, no paraphrase). Safe but small
gain (13.2 → 12.8 %), adds ~5 min per hour of speech on a Mac (~2 min on Linux with llama.cpp), peak
~7 GB RAM / ~6 GB VRAM; needs the model prefetched once: native installer `--llm` (on Linux it
also installs the llama.cpp build, without which model mode falls back to the raw transcript),
Docker `docker compose -f docker/compose.yaml run --rm rt rt-prefetch --llm` (llama.cpp is built into the image;
`rt-prefetch --check` tells whether everything is cached). Then
the edit request's `request.state` is `already post-edited by local model …`; when an agent is
allowed to see the text, still do step 4 on top. If the local model fails, the job still
succeeds with the raw transcript (`result.local_edit_failed: true`, `state: raw ASR`;
reason in `GET /jobs/{id}/log`) → do step 4, or tell the user it is unedited.

## 5. Outputs

`references/outputs.md` has the full schema. In short, per job:
`transcript.{md,txt,srt,json}` (current version), `transcript_raw.json` (untouched ASR, once
any edit was applied), `<input stem>.mp3`, `edit_request.json` + `edit_input.tsv` +
`edit_rules.md` (headless hand-off), `word_confidence.json` (per-word ASR confidence of the raw
transcript, separate from it) + `edit_confidence.tsv` (its low-confidence words), `edits_local*.json` + `local_edit_log.json` (model mode),
`agent_edits*.json` (your edits), `result.json` (manifest), `pipeline_status.json` (stage).
`transcript.json`: `{source, asr_model, lang, speakers, duration_sec, edited?, utterances:[{speaker, start, end, lang, text, orig_i?}]}`.

### Word confidence

Each job also scores every recognised word (0..1, per model) — kept **separate** from the
transcript, which stays byte-identical:
- `word_confidence.json`: `{low_threshold, utterances: [{i, speaker, words: [[word, p, model]]}]}`,
  `i` = raw utterance index (as in `edit_input.tsv` / the edit batches); the words joined = the raw line;
  `model` = `gigaam` (ru turns on Linux / Modal), `whisper` (ru on a Mac, fallbacks) or `parakeet` (uk/en) —
  compare `p` only with `low_threshold[model]`.
- `edit_unclear.tsv` = `unclear` in the edit request: `i<TAB>fragment` where several neighbouring words
  are unsure. In the post-edit restore the words from the context, or replace exactly that fragment with
  `[нерозбірливо]`; about a third of them are right as they are (rules in `edit_rules.md`).
- `edit_confidence.tsv` = `low_confidence` in the edit request: `i<TAB>word(p) …` for lines
  with words below the threshold (0.8).
- Meaning (eval set): ~10 % of words are flagged and ~40 % of those are ASR errors (4× the base
  rate); ~40 % of all errors are flagged. A pointer for the post-edit, not a verdict.
- Refers to the RAW lines; edits don't update it; a hint rerun recomputes it. Off:
  `RT_WORD_CONFIDENCE=0`.

Full guide (format, how to use it in the post-edit and the hint, lifecycle): `references/confidence.md`.

## 6. Options (`options` of `POST /jobs` and `/jobs/from-path`)

`mode` headless|model · `speakers` (1–20) / `min_speakers` / `max_speakers` · `lang` uk|ru|en
(force one language; default per-turn detection) · `langs` (allowed set, default `uk,ru,en`) ·
`prompt` (hint, ≤ 2000 chars) · `llm` · `no_diarize` (no speaker separation, for a monologue
or plain text: txt `[HH:MM:SS] text`, md `**[HH:MM:SS]** \`lang\`: text`, srt cues without a label;
`transcript.json` gets `"diarized": false` and keeps `speaker` = `Спікер 1`) · `preproc`
none|norm|speech|denoise|nlm (default norm) · `overlap` (also transcribe overlapped speech) ·
`no_mp3` · `debug` (`debug_segments.json`) · `model` (ASR backend; default hybrid — others are
for experiments only).

## 7. Limits and troubleshooting

- Heavy crosstalk in meetings stays the weakest case (~25 % errors on English AMI meetings).
- Short replies (< 0.5 s, "угу") are dropped by design.
- `failed` job → `GET /jobs/<id>` → `error` (last log lines) or `GET /jobs/{id}/log?tail=80`:
  - "No Hugging Face token" → `references/deploy.md` (token setup; never print the token);
  - "No audio track" / "ffmpeg could not read" → not a readable audio/video file;
  - "interrupted by server shutdown" / "interrupted by server restart" / "timeout after …s" →
    resubmit with `POST /jobs/{id}/rerun` (timeout: `RT_JOB_TIMEOUT`);
  - anything else → show the user the error lines, don't retry blindly.
- Harmless lines in job logs (don't report them as the cause): `torchcodec is not installed
  correctly`, `xnack 'Off' was requested`, `Flash/Mem Efficient attention … experimental`,
  `MIOpen RNN … falling back`. In a container the VRAM peak may show `0` (the sampler can't read it).
- HTTP errors: 403 path outside allowed dirs · 404 file/job not found · 409 job not done yet
  (or rerun/purge of a running job) · 422 invalid options or edits (`detail` says which).
- Platforms: Apple Silicon macOS (native only) and Linux with an AMD GPU (native or Docker) are
  validated; Linux NVIDIA is wired but not validated. Windows, Docker on Windows/WSL2 and Docker
  Desktop on a Mac are not supported — say so instead of improvising an install.
  `/health` → `pipeline` shows `platform`, `implemented`, `vendor`, `gpu`.
  Install / operate / uninstall: `references/deploy.md`, `references/services.md`.
- Quality numbers: `$RT/README.md`.
