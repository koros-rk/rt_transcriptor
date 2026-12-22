# rt-transcriptor documentation

rt-transcriptor turns recorded calls, meetings and videos into speaker-separated, readable
transcripts. It handles Ukrainian, Russian and English, including code-switching and English IT
terms inside Ukrainian or Russian speech. Run locally, speech recognition happens on your own machine
and recordings go nowhere else. In the hosted setup the server runs on Railway, Modal recognises the
speech and Claude Haiku corrects the text ([operations.md](operations.md#hosted-railway--modal)).

The system has these parts:

| Part | Package / folder | What it does |
|---|---|---|
| Pipeline backend | `pipeline/` (`rt_pipeline`) | ffmpeg → pyannote diarization → per-turn language-ID → Parakeet UK / Whisper → filters → transcript files. Finishing mode `headless` (an agent post-edits) or `model` (a local LLM post-edits behind a guard). |
| Communication backend | `server/` (`rt_server`) | FastAPI HTTP API, SQLite job queue with one worker, one pipeline process per job; on a hosted server MCP at `/mcp/` for people's agents (login with the bot's account). |
| Meeting recorder | `recorder/` | Chrome / Firefox extension: records your Google Meet and Zoom (web) meetings and streams them to the server's public API (users, 14-day retention, webhooks). |
| Telegram bot | `bot/` (`rt_bot`) | Hosted setup: accounts, recordings, files, sharing, connected agents. |
| Modal client | `remote/` (`rt_remote`) | The same pipeline command, run on a Modal GPU. |
| Agent skill | `skill/rt-transcriptor/` | Tells a coding agent (Claude Code) how to install, run and call the service, and how to do the readable post-edit. |

## Documents

| Document | Read it for |
|---|---|
| [presentation/rt-transcriptor-opys-servisu.pdf](presentation/rt-transcriptor-opys-servisu.pdf) | What the service does, for people who are not developers (Ukrainian, 7 pages; source: `presentation/opys-servisu.html`) |
| [architecture.md](architecture.md) | Component diagram, repository layout, process model, platform status, pinned versions and how to upgrade them, security model |
| [pipeline.md](pipeline.md) | How the pipeline works step by step: stages, turns, language choice (priors and thresholds), diarization cache, hallucination filter, ASR routing, outputs, the local-edit guard, word confidence; the internal interfaces (Platform, AsrBackend, LocalLLM, Hybrid router, child workers, llama-server protocol) |
| [interfaces.md](interfaces.md) | Every interface between the parts: pipeline CLIs (arguments, exit codes, stdout/stderr, environment variables), every file a job writes (schemas, writer, readers), server ↔ pipeline, HTTP API, MCP tools, skill ↔ server |
| [workflows.md](workflows.md) | Sequence diagrams: headless job end to end (with the hint rerun and agent edits), model-mode job, cancel, server restart |
| [operations.md](operations.md) | Installing and running on macOS and Linux (native or Docker): prerequisites, installer flags, the Docker image, services, settings, data locations, verify, update, uninstall, development runs, tests, troubleshooting, expected harmless warnings |
| [design/recorder-extension.md](design/recorder-extension.md) | The meeting recorder: design, decisions, live test results and what is still open (Ukrainian). Use: [recorder/README.md](../recorder/README.md); API: [interfaces.md → Public API](interfaces.md#public-api-recorder-extension-bot-front); public access: [operations.md](operations.md#public-access-browser-recorder) |
| [design/modal-backend.md](design/modal-backend.md) | rt-server without a GPU (Railway), transcription on Modal: design, decisions, test results, what is still open (Ukrainian) |
| [design/telegram-bot.md](design/telegram-bot.md) | Telegram bot (accounts, recordings, file upload, sharing): design and decisions (Ukrainian) |
| [design/transcript-editor.md](design/transcript-editor.md) | Transcript editing by a model after transcription (Claude Haiku 5.5, Qwen3.5 9B): design, quality and price; the server part with Haiku is done (Ukrainian) |
| [design/mcp.md](design/mcp.md) | MCP for people's agents: login with the bot's account, tools, security review (Ukrainian) |
| [design/meeting-bot.md](design/meeting-bot.md) | Backlog: a bot that joins meetings by itself (Meet refuses automated guests) |
| [quality.md](quality.md) | Measured quality, cost and speed of the production path on 50 public recordings |
| [word-confidence.md](word-confidence.md) | How per-word confidence is computed and how well it predicts errors (eval numbers) |
| [plan-linux-windows-gpu.md](plan-linux-windows-gpu.md) | The Linux GPU port: plan and per-phase results (historical record; its Windows phase was dropped) |

The agent-facing guide is [`skill/rt-transcriptor/SKILL.md`](../skill/rt-transcriptor/SKILL.md)
with its `references/` folder. These docs describe the same system for people who maintain it.

## Platform status

| Platform | Status |
|---|---|
| macOS, Apple Silicon (MLX + MPS) | Implemented and validated on the eval set |
| Linux x86_64, AMD GPU (ROCm from pip) | Implemented and validated (RX 7800 XT, 2026-12-06), headless and model mode |
| Linux x86_64, NVIDIA GPU (CUDA) | Headless validated on L4 and A10 (2026-12-12, `deploy/modal/`); model mode **not validated** |
| Linux, CPU only | Works, roughly 10× slower than a GPU |
| Linux x86_64 in Docker | `docker/`: same stack in an Ubuntu 24.04 image (AMD `rocm` image; `cuda` wired, not validated; `cpu`), published on host 127.0.0.1:8765 only |
| Windows (native, or Docker Desktop / WSL2) | **Not supported** (dropped 2026-12-10, never validated) |
| Intel Mac, macOS in Docker, other OSes | Not supported (MLX needs native Apple Silicon) |

## Quick start

```bash
# macOS (Apple Silicon): brew install uv ffmpeg; accept the pyannote community-1 terms on Hugging Face
scripts/install.sh --prefetch --skill --launchd
curl -s http://127.0.0.1:8765/health
```

Linux (native installer or Docker): see [operations.md](operations.md).
