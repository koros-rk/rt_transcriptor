# rt-transcriptor

Local, speaker-separated transcription of calls / meetings / videos in Ukrainian, Russian and
English (mixed, with English IT terms). Run locally, audio stays on your own machine; the hosted setup
(Railway + Modal) processes it in the cloud. The optional browser extension records Google Meet / Zoom
(web) meetings and sends them to your own server.

**Documentation:** [`docs/`](docs/README.md) — architecture, pipeline internals, every interface
(CLIs, files, HTTP API, MCP), workflows with sequence diagrams, and installation / operations on
macOS and Linux (native or Docker). Windows is not supported.

```
rt_transcriptor/
├── pipeline/   pipeline backend  — `rt-pipeline` package: rt-transcribe, rt-apply-edits, rt-local-edit
├── server/     communication backend — `rt-server` (HTTP API + job queue; MCP at /mcp/ for people's agents on a hosted server)
├── remote/     `rt-transcribe-modal`: the same pipeline command, run on a Modal GPU (`RT_PIPELINE=modal`)
├── bot/        Telegram bot: accounts, recordings, files, sharing (hosted setup)
├── recorder/   browser extension (Chrome, Firefox): records Meet / Zoom-web meetings, sends them to rt-server
├── skill/      agent skill — how to deploy, talk to the service, headless / model modes, outputs
├── docs/       project documentation (start at docs/README.md)
├── docker/     Linux container: Dockerfile (GPU=rocm|cuda|cpu), compose.yaml (+ nvidia / cpu overrides)
├── deploy/     Caddyfile for public access to the recorder API; modal/: the pipeline as a Modal app, NVIDIA check
└── scripts/    install.sh (macOS) / install-linux.sh (Linux): envs, models, skill link, service
```

Quick start (Apple Silicon Mac): `brew install uv ffmpeg`, accept the terms of
`pyannote/speaker-diarization-community-1` on Hugging Face and export `HF_TRANSCRIPTION_TOKEN`, then

```bash
scripts/install.sh --prefetch --skill
server/.venv/bin/rt-server            # or: scripts/install.sh --launchd
```

Linux with an AMD GPU (ROCm runtime from pip, no system ROCm; see `skill/rt-transcriptor/references/deploy.md`):

```bash
scripts/install-linux.sh --llm --service --skill
```

Linux in Docker (AMD by default; settings in `docker/.env`, see `docs/operations.md` → Linux: Docker):

```bash
cp docker/env.example docker/.env      # uid/gid, GPU groups, GFX target, folders
docker compose -f docker/compose.yaml build
docker compose -f docker/compose.yaml run --rm rt rt-prefetch --llm
docker compose -f docker/compose.yaml up -d   # http://127.0.0.1:8765 (host loopback only)
```

Supported: macOS (Apple Silicon, native only: MLX does not run in a container) and Linux x86_64
(native or Docker on a Linux host). **Windows is not supported**, also not through Docker Desktop /
WSL2.

## Meeting recorder (`recorder/`)

A browser extension for your own Google Meet and Zoom (web client) meetings: **● Record / ■ Stop** on
the meeting page, every participant plus your microphone (muting yourself mutes the recording), at
most 2 hours, stops after the call ends. Packets go to your `rt-server`, which transcribes them and
deletes everything after 14 days. Build and use: [`recorder/README.md`](recorder/README.md); server
side (users, public access): [`docs/operations.md`](docs/operations.md#public-access-browser-recorder).
Status: tested live in Firefox on Meet and Zoom; Chrome so far only in automated tests.

## 1. Pipeline backend (`pipeline/`)

```
ffmpeg (16 kHz wav + mp3) → loudness levelling (ASR input only)
→ pyannote community-1 diarization (child process, cached by audio hash + model revision)
→ per speaker turn: Whisper turbo language-ID with a per-speaker prior; surzhyk is told from Russian by its words
→ uk/en turns: Parakeet TDT 0.6B v3 UK (child process), short ones heard with their neighbours · ru turns: GigaAM-v4 in a child process without network (Linux), Whisper turbo with same-speaker context (Mac, fallback)
→ hallucination filter → utterances → domain terms by sound (`--terms FILE`) → transcript.{md,txt,srt,json}
→ finishing mode:
     headless (default): edit_request.json + edit_input.tsv + edit_rules.md for a final agent,
                         + edit_unclear.tsv: places to restore or to mark [нерозбірливо]
     model:              + local LLM post-edit (Qwen3.5 9B default) with a per-pair guard
```

CLI: `rt-transcribe INPUT [-o DIR] [--mode headless|model] [--llm qwen3.5-9b] [--speakers N] [--lang uk] ...`
(`--help`, `--platform-info`); `rt-prefetch [--llm] [--check]` downloads / checks the pinned models. Importable API: `rt_pipeline.pipeline.run(RunOptions(...))`.

Module map (`src/rt_pipeline/`): `config` (constants, pinned revisions) · `util` (log, token,
pinned snapshots) · `audio` (ffmpeg) · `diarize` · `lid` (language choice) · `filters`
(hallucinations) · `asr` (per-turn driver) · `turns` · `outputs` (files + edit request) ·
`edits` (apply edits) · `local_edit` (model mode + guard) · `terms` (domain terms) · `wide` (short turns
with their neighbours) · `unclear` (places for the editor) · `netlock` (no network for third-party model code) · `workers` (child processes) ·
`pipeline` (orchestration) · `cli` · `prompts/` (correct.md for agents, correct_local.md for
local models, glossary.md = the hint-writing prompt, the same text as the skill's
`references/hint.md`; not used by the pipeline code itself).

### Platforms

`platforms/base.py` defines what is hardware-specific: the diarization device, ASR backends
(`has_lid`, `lang_probs`, `transcribe`, optional `prefetch`), memory release, and the local LLM
runtime (`chat_prompt`, `stream`, `peak_memory_gb`). Everything else is shared.

| Platform | Status | Backends |
|---|---|---|
| `mac` (Apple Silicon) | implemented, validated | MLX Whisper + MLX LLMs, torch on MPS (pyannote, Parakeet UK) |
| `linux` (AMD, ROCm) | implemented, validated 2026-12-06 (RX 7800 XT) | pyannote, openai-whisper turbo and Parakeet UK on torch-ROCm (one process); llama.cpp `llama-server` (Vulkan) + Qwen3.5 9B GGUF for model mode. Eval: WER-tol (no AMI) 13.55 % vs mac 13.29 % (details: `docs/plan-linux-windows-gpu.md`) |
| `linux` (NVIDIA, CUDA) | headless validated 2026-12-12 (L4, A10; eval WER equal to AMD); model mode and the Docker image not yet | same backends with `--extra cuda` |
| `linux` in Docker | image for `rocm` (llama.cpp HIP build for one `GFX` target), `cuda` (not validated), `cpu` | same backends; see `docker/` |

Windows was dropped on 2026-12-10 (never validated on hardware); other OSes are refused with a
clear message.

Detection is automatic (`RT_PLATFORM` overrides). To add a platform: implement `Platform` in
`platforms/<name>.py`, add its dependencies with environment markers / an extra in
`pyproject.toml`, `uv lock`, and validate on the eval set (numbers must match mac within noise).

### Quality (eval set, tolerant WER, readable reference where available)

| | ASR (default) | + local model (Qwen3.5 9B) | + agent post-edit (blind) |
|---|---|---|---|
| 18 public samples (FLEURS uk/ru/en dialogues, uk+en IT, ru+en code-switching) | 10.4 % | 10.3 % | 6.0 % |
| the same plus the interview below (19 samples, the number quoted elsewhere) | 13.2 % | 12.8 % | 8.2 % |
| real 15-min Ukrainian interview (readable reference) | 21.5 % | – | 14.7 % |
| English meetings with crosstalk (AMI) | 25.5 % | – | (penalised by verbatim reference) |

Speed on an M5 / 16 GB: ~10× realtime for ASR; model mode adds ~5 min per hour of speech.
Peak memory: ~4 GB headless, ~7 GB model mode.

**The whole production path (Modal + Haiku), 2026-12-22:** 50 public recordings, 18.7 h: 11.9 % word errors, 11.0 % without
fillers and repeats; about $0.12 per hour of audio. By language and with caveats: [docs/quality.md](docs/quality.md).

Changes of 2026-12-14/15 on a larger set (50 public test files and live calls; details and numbers in
[docs/pipeline.md](docs/pipeline.md)): surzhyk routed by its words, domain terms, short turns heard with
their neighbours, GigaAM-v4 for Russian on Linux (12× faster than Whisper, same accuracy), unclear places
for the editor.

The eval tooling and test samples are kept locally and are not part of this repository.

### Pinned versions

`pipeline/uv.lock` and `server/uv.lock` (exact versions, `exclude-newer = 2026-12-06`), and
model commits in `MODEL_REVISIONS` (`pipeline/src/rt_pipeline/config.py`; Linux also
`WHISPER_CHECKPOINTS`, `GGUF_MODELS` and the llama.cpp tag + SHA-256 in the Linux installer and the Dockerfile). The pipeline package
was verified to give byte-identical transcripts and local-model edits to the validated state.
Upgrade deliberately: change versions/revisions, move `exclude-newer`, `uv lock`, re-run the eval
and compare with the numbers above (procedure: `docs/architecture.md`, "Upgrading a pin safely").

### Which model corrects the text

| Setup | Default | State |
|---|---|---|
| Local (Mac or Linux) | Qwen: the text stays on the machine | `--mode model`, Qwen3.5 9B |
| Hosted (Railway + Modal) | Claude Haiku 5.5 through Anthropic's API | `RT_EDITORS=haiku` |
| Own servers, e.g. a company for its staff | any combination of parts and settings | the server's editor knows only `haiku` so far; Qwen by address is planned ([design](docs/design/transcript-editor.md), E3) |

## 2. Communication backend (`server/`)

FastAPI + a SQLite job store + one worker thread that runs `rt-transcribe` per job in its own
process (one job at a time; a crash never takes the server down). There is no local MCP: the skill
talks to the HTTP API. On a hosted server with `RT_PUBLIC_URL`, `/mcp/` serves the agents of people
who log in with the Telegram bot's account (OAuth; `docs/design/mcp.md`).
Endpoints, options and settings: `skill/rt-transcriptor/references/api.md` and
`docs/interfaces.md`.
Defaults: `127.0.0.1:8765`, data in `~/.local/share/rt-transcriptor`, path jobs limited to the
home folder, optional `RT_API_KEY` (required to listen on a non-local address).

## 3. Skill (`skill/rt-transcriptor/`)

`SKILL.md` + `references/` (api, outputs, deploy, services, confidence, hint rules). `scripts/install.sh --skill`
links it into `~/.claude/skills/rt-transcriptor`.
