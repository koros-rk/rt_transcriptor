# Architecture

## Components

```mermaid
flowchart LR
    subgraph Agent side
        A["Coding agent<br/>(Claude Code + skill/rt-transcriptor)"]
        U["User / scripts<br/>(curl, HTTP clients)"]
    end
    R["Meeting recorder<br/>recorder/ (Chrome, Firefox)"]

    subgraph Server["rt-server (server/, one process)"]
        G["Guard<br/>Host / Origin / API key"]
        API["FastAPI HTTP API<br/>api.py"]
        MCPH["MCP streamable HTTP at /mcp/<br/>people's agents, OAuth (RT_PUBLIC_URL)"]
        DB[("SQLite<br/>jobs.sqlite")]
        W["Worker thread<br/>one job at a time"]
        PUB["Public API<br/>public_api.py: /auth, /me, /recordings"]
        HK["Housekeeper thread<br/>assembly, webhooks, retention"]
    end

    subgraph Pipeline["Pipeline (pipeline/.venv, one process tree per job)"]
        CLI["rt-transcribe<br/>cli.py → pipeline.run()"]
        FF["ffmpeg"]
        DW["diarize worker<br/>python -m rt_pipeline.workers diarize"]
        AW["asr worker (mac only)<br/>python -m rt_pipeline.workers asr"]
        LE["local edit<br/>python -m rt_pipeline.local_edit"]
        LS["llama-server<br/>(Linux model mode)"]
        AE["rt-apply-edits"]
    end

    FS[("Job folder<br/>&lt;data&gt;/jobs/&lt;id&gt;/")]
    HC[("Model caches<br/>~/.cache/huggingface<br/>~/.cache/rt-transcriptor")]

    A -- "HTTP" --> G
    U -- "HTTP" --> G
    R -- "HTTPS via Caddy (or loopback):<br/>login, 10-s WebM packets" --> G
    G --> PUB
    PUB --> HK
    HK -- "recording.webm → job" --> DB
    G --> API
    G -- "a person's MCP token" --> MCPH
    MCPH -- "the person's recordings" --> PUB
    API --> DB
    API -- "subprocess per edit batch" --> AE
    W --> DB
    W -- "spawns, own process group / Job Object" --> CLI
    CLI --> FF
    CLI --> DW
    CLI --> AW
    CLI --> LE
    LE --> LS
    LE --> AE
    CLI -- "writes" --> FS
    AE -- "rewrites transcript.*" --> FS
    API -- "reads" --> FS
    DW --> HC
    CLI --> HC
```

- **The server never imports torch or MLX.** It lives in its own virtual environment
  (`server/.venv`) and talks to the pipeline only through command lines (`rt-transcribe`,
  `rt-apply-edits`) and files in the job folder. A pipeline crash or out-of-memory kill never takes
  the server down.
- **One job at a time.** The pipeline uses the whole GPU (or unified memory on a Mac), so the
  server has exactly one worker thread. Other jobs wait in a FIFO queue.
- **MCP is for people, not for this machine.** `/mcp/` exists only on a hosted server with
  `RT_PUBLIC_URL`; an agent logs in with the person's account from the Telegram bot (OAuth,
  `oauth.py`) and sees only that person's recordings. There is no local or admin MCP: the skill and
  scripts on the server's machine use the HTTP API (`/jobs`, `service.py`).
- **The meeting recorder is a separate client.** The extension in `recorder/` captures the audio of
  the meeting page and uploads it in packets to the public API. The server assembles the packets
  into one file and queues an ordinary job for it, so the pipeline knows nothing about meetings.
  Public users have their own accounts and sessions; admin routes are never reachable through the
  proxy. A housekeeper thread also deletes recordings **and all finished jobs** after
  `RT_RETENTION_DAYS` (14).
- **The skill is documentation, not code.** It tells an agent which MCP tools or HTTP calls to make
  and in which order, and it carries the post-edit rules. The pipeline writes the same rules into
  every job (`edit_rules.md`).

## Process model of one job

```
rt-server (uvicorn, worker thread)
└── rt-transcribe                                own session / process group
    ├── ffmpeg                                     extraction, pre-processing, silencedetect
    ├── python -m rt_pipeline.workers diarize ...  pyannote on mps / cuda / cpu, then exits
    ├── python -m rt_pipeline.workers asr ...      mac only: Parakeet UK on torch (MLX stays in the parent)
    └── python -m rt_pipeline.local_edit ...       model mode only
        └── llama-server                           Linux model mode, 127.0.0.1:<random port>
```

Why child processes:
- **Diarization** runs in a child on every platform. On macOS torch must not share a process with
  MLX, and on every OS the child releases pyannote's memory when it exits.
- **Parakeet UK on macOS** runs in a child for the same torch/MLX reason. On Linux it
  runs inside the pipeline process (one GPU context).
- **The local LLM** runs in a child after the ASR memory was released. On Linux that child
  starts `llama-server`, which stays in the job's process group.

Cancel, timeout and server shutdown end the whole tree; see
[interfaces.md → Server ↔ pipeline](interfaces.md#server--pipeline).

## Repository layout

```
rt_transcriptor/
├── README.md                         project overview, quality numbers
├── docs/                             this documentation
├── pipeline/                         pipeline backend (Python package rt_pipeline)
│   ├── pyproject.toml, uv.lock       pinned dependencies; extras rocm / cuda
│   ├── src/rt_pipeline/
│   │   ├── config.py                 constants, thresholds, pinned model revisions, env defaults
│   │   ├── util.py                   logging, HF token lookup, pinned snapshots, worker command
│   │   ├── audio.py                  ffmpeg extraction + ASR pre-processing filters
│   │   ├── diarize.py                pyannote in a child process + cache
│   │   ├── turns.py                  turn merging, pause windows, utterances, speaker names
│   │   ├── lid.py                    per-turn language choice (speaker priors)
│   │   ├── words.py                  Ukrainian or Russian by the words (surzhyk check)
│   │   ├── filters.py                hallucination filter
│   │   ├── asr.py                    per-turn transcription driver
│   │   ├── netlock.py                takes the network away from a child that runs a model's own code
│   │   ├── wide.py                   short turns heard together with their neighbours
│   │   ├── terms.py                  domain terms: names written as they sound -> right spelling
│   │   ├── outputs.py                transcript files, edit request, word-confidence files
│   │   ├── edits.py                  rt-apply-edits
│   │   ├── local_edit.py             rt-local-edit: model mode + guard
│   │   ├── confidence.py             per-word confidence maths
│   │   ├── confidence_hooks.py       never-fail glue for the backends
│   │   ├── gpu_mem.py                device-wide VRAM sampler (llama-server peak)
│   │   ├── workers.py                child-process entry points (diarize, asr)
│   │   ├── pipeline.py               orchestration: run(RunOptions) → RunResult
│   │   ├── cli.py                    rt-transcribe
│   │   ├── prefetch.py               rt-prefetch: download / offline-check the pinned models
│   │   ├── backends/                 hybrid router, transformers (HfWhisper, HfTdt), openai-whisper (TorchWhisper), GigaAM
│   │   ├── llm/llamacpp.py           llama-server manager + LlamaCppLLM
│   │   ├── platforms/                base.py (interfaces), mac/, linux.py
│   │   └── prompts/                  correct.md (agent rules), correct_local.md (local LLM), glossary.md (hint prompt)
│   └── tests/                        offline unit tests (fake whisper, fake llama-server)
├── server/                           communication backend (Python package rt_server)
│   ├── pyproject.toml, uv.lock
│   ├── src/rt_server/
│   │   ├── config.py                 Settings from RT_* environment variables
│   │   ├── paths.py                  per-user folders, env-file reader
│   │   ├── api.py                    FastAPI app, Guard, endpoints
│   │   ├── jobs.py                   SQLite JobStore, Worker thread, option → CLI flag mapping
│   │   ├── proc.py                   process tree (POSIX process group)
│   │   ├── mcp_tools.py              MCP tools of a person's agent (/mcp/)
│   │   ├── oauth.py                  MCP login: OAuth 2.1 with the bot's accounts, login page
│   │   ├── service.py                /jobs operations (HTTP routes)
│   │   ├── main.py                   rt-server entry point (uvicorn)
│   │   └── background.py             start with the env file read in + server.log
│   └── tests/
├── skill/rt-transcriptor/            agent skill: SKILL.md + references/
├── docker/                           Linux image: Dockerfile, compose.yaml (+ nvidia / cpu overrides),
│                                     entrypoint.sh, llama-server.sh (wrapper), env.example
└── scripts/                          install.sh (macOS), install-linux.sh (Linux)
```

`pipeline/eval/` (evaluation tooling and samples) is in `.gitignore`: it is kept locally and is
not part of the public repository.

## Platform layer

All hardware-specific code sits behind `platforms/base.py` (details in
[pipeline.md → Internal interfaces](pipeline.md#internal-interfaces)). Everything else (ffmpeg,
turns, language choice, filters, outputs, edits, the local-edit guard, the server, the skill) is
shared.

| | mac | linux (native or Docker) |
|---|---|---|
| Class | `MacPlatform` | `LinuxPlatform` |
| `implemented` | true | true |
| Diarization device | `mps`, fallback `cpu` | `cuda` (ROCm and CUDA builds), else `cpu`; fallback `cpu` |
| Default ASR (`hybrid`) | MLX Whisper large-v3-turbo + Parakeet UK (transformers on MPS) in a child process | openai-whisper `turbo` (language-ID, fallback) + Parakeet UK (transformers) in one process; GigaAM-v4 (Russian) in a child without network |
| Local LLM | mlx-lm: `qwen3.5-9b` (default), `qwen3.5-4b`, `gemma3-12b`, `qwen3-14b` | llama.cpp `llama-server` + Qwen3.5 9B Q4_K_M GGUF (`qwen3.5-9b` only); native: the installer's Vulkan build, Docker: built in the image (HIP / CUDA / CPU) |
| GPU profile | – | `rocm` / `cuda` / `cpu` from the installed torch build (`RT_GPU_PROFILE` overrides) |

Detection: `RT_PLATFORM=mac|linux` overrides; otherwise `darwin`+`arm64` → mac, `linux*` → linux.
Anything else (Windows, Intel Macs, other OSes) raises `NotSupported` with a message naming the
supported targets. Windows support was removed on 2026-12-10; Docker Desktop on Windows / WSL2 is
not a supported target either (no `/dev/kfd` there).

## Pinned versions

Every input that changes the numbers is pinned:

| What | Where | Pin |
|---|---|---|
| Python packages, pipeline | `pipeline/pyproject.toml` (exact `==`), `pipeline/uv.lock` | `exclude-newer = 2026-12-06`; Python 3.13 (`.python-version`; `>=3.12,<3.14`) |
| Python packages, server | `server/pyproject.toml`, `server/uv.lock` | same |
| Hugging Face models | `MODEL_REVISIONS` in `pipeline/src/rt_pipeline/config.py` | commit hash per repo; `util.pinned()` downloads exactly that commit |
| openai-whisper checkpoint (Linux) | `WHISPER_CHECKPOINTS` in `config.py` | SHA-256 of the `.pt` file; `TorchWhisper` refuses a package whose download URL has another digest |
| GGUF for llama.cpp | `GGUF_MODELS` in `config.py` | repo → (commit, file) |
| llama.cpp build | `LLAMA_CPP_BUILD` in `config.py` **and** `LLAMA_TAG` + asset SHA-256 in `scripts/install-linux.sh` **and** `LLAMA_TAG` / `LLAMA_COMMIT` in `docker/Dockerfile` | tag `b13024` (commit `2ed8d09…`) |
| Diarization cache | key includes model, revision and installed `pyannote.audio` version | an upgrade never reuses old turns |

Main package versions in the locks: torch 2.15.0, transformers 5.26.0, pyannote-audio 4.2.0,
huggingface-hub 2.6.0, numpy 2.5.5, soundfile 0.14.0; mac: mlx 0.32.5, mlx-whisper 0.4.3,
mlx-lm 0.32.2, parakeet-mlx 0.8.0; Linux: openai-whisper 20250625, torchaudio 2.11.1
(extras), Linux ROCm: rocm 7.14.1 runtime packages and triton-rocm 3.9.0 from the PyTorch ROCm 7.14
index; NVIDIA: CUDA 13.2 wheels (`cu132` index). Server: fastapi 0.165.2, uvicorn 0.55.0,
python-multipart 0.0.34, httpx 0.29.0, mcp 2.3.0, pydantic 2.14.4. Tests: pytest 9.2.0.

Notes on the lock:
- `rocm` and `cuda` extras conflict (declared in `[tool.uv] conflicts`).
- PyPI `triton` is overridden away everywhere (`override-dependencies`) because torch-ROCm ships the
  same module as `triton-rocm`; inference does not need triton.
- The PyTorch indexes publish no upload dates, so those packages are exempt from `exclude-newer`
  and pinned to exact versions instead.
- The lock covers only the supported targets (`[tool.uv] environments`: macOS arm64, Linux).
- On Linux, always sync with the extra (`--extra rocm` / `--extra cuda`). A plain `uv sync` or
  `uv run` in `pipeline/` installs the generic torch build and the GPU is lost; the pipeline then
  logs `WARNING: a GPU is present but torch ... cannot use it`.

### Upgrading a pin safely

The eval set (public samples plus a private reference, kept locally in `pipeline/eval/`, not in
this repository) is the gate. The published reference numbers are in the top-level `README.md`
(tolerant WER without AMI: 13.2 % raw ASR on the Mac, 12.8 % with the local model, 8.2 % with a
blind agent post-edit) and per-phase Linux numbers in `plan-linux-windows-gpu.md`.

1. **Record a baseline on the current commit.** Run the eval set (and, for model mode, the
   model-mode eval) and keep the transcript folders.
2. **Change one thing at a time**: a version in `pyproject.toml` (then `uv lock`, moving
   `exclude-newer` only if needed), a commit in `MODEL_REVISIONS`, a digest in
   `WHISPER_CHECKPOINTS`, a GGUF commit, or the llama.cpp tag (change the tag *and* the asset
   SHA-256 values in both installers *and* `LLAMA_CPP_BUILD`, then re-run the installer with
   `--llm` / `-Llm`).
3. **Byte-identity check** for changes that should not change results (refactors, a server-only
   upgrade, tooling): run a few samples before and after with the same diarization cache and
   compare `transcript.json`, `word_confidence.json` and, in model mode, `edits_local.json`
   byte for byte. A difference means the change is not neutral; investigate before going on.
4. **Eval check** for changes that may change results (any model or ML package): run the whole
   eval set and compare per sample and overall against the baseline. The gates used during the
   Linux port were: overall tolerant WER (no AMI) within +0.5 pt, no single sample worse by more
   than 3 pt without an explained cause, language and speaker accuracy within 1 pt, and for model
   mode no worse than raw ASR + 0.1 pt.
5. Note that a pyannote or diarization-model change invalidates the diarization cache by design
   (new key); a Whisper/Parakeet change does not touch it.
6. Run the unit tests (`pipeline/tests`, `server/tests`, see [operations.md](operations.md#tests)).
7. On each validated platform, re-run the installer (`uv sync --locked` refuses a lock that does
   not match `pyproject.toml`) and prefetch the new models, so the service keeps running with
   `HF_HUB_OFFLINE=1`.

## Security model

Threats considered: other local users, web pages in the user's browser (DNS rebinding, cross-site
requests), other machines on the network, and untrusted API callers choosing models or paths.

| Control | Where | Effect |
|---|---|---|
| Loopback bind by default | `RT_HOST=127.0.0.1`; `main.py` | `rt-server` refuses a host other than `127.0.0.1` / `localhost` / `::1` unless `RT_API_KEY` is set |
| API key (optional) | `Guard` in `api.py` | when `RT_API_KEY` is set, every request except `GET /health` and the public routes — REST, `/docs`, `/openapi.json` — needs `Authorization: Bearer <key>` or `X-API-Key: <key>`; compared in constant time; 401 otherwise |
| Host allow-list | `Guard` | `Host` must be `127.0.0.1`, `localhost`, `[::1]`, the bound host if it is a specific address, or a name in `RT_ALLOWED_HOSTS` (`*` = any); 421 otherwise. Blocks DNS rebinding |
| Origin check | `Guard` | a request with an `Origin` header whose host is not allowed, or `Origin: null`, gets 403. Blocks cross-site requests from browser pages |
| Path allow-list | `POST /jobs/from-path` | path must be absolute (422) and, after resolving symlinks, inside `RT_ALLOWED_DIRS` (default: the home folder) — checked before existence so outside files are not probed (403) |
| Upload and download names | `_safe_name`, `/files/{name}` | upload names are reduced to a safe basename; downloads are confined to the job's `out/` folder |
| Strict input models | `JobOptions`, `Edit` (pydantic `extra="forbid"`), MCP `_jid` | unknown options and malformed edits are 422; MCP job ids must be 12 hex characters |
| Pinned models only | `pipeline.py` | `--model` / `--llm` (which API callers control) must be a known alias or pinned repo, or an existing local folder; arbitrary Hugging Face repos need `RT_ALLOW_UNPINNED=1` on the server side |
| Offline service | installers, Docker entry point | when all pinned models are cached (`rt-prefetch --check`) the service runs with `HF_HUB_OFFLINE=1`: no network access, a missing model fails fast |
| Token handling | `util.get_token`, `diarize.py` | the Hugging Face token is never logged; it reaches the diarize worker through its environment (`HF_TOKEN`), not argv |
| llama-server | `llm/llamacpp.py` | bound to 127.0.0.1 on a random port with a random 48-hex-character API key passed through a 0600 temp file (not argv), deleted after start; dies with the pipeline (process group; Linux `PR_SET_PDEATHSIG`) |
| Secrets at rest | installers | macOS plist and Linux env file mode 600, Linux config folder 700; Docker: `docker/.env` is git-ignored, the HF token lives on the `/models` volume |
| Docker port | `docker/compose.yaml`, `entrypoint.sh` | rt-server listens on 127.0.0.1 inside the container; socat forwards to it and compose publishes only on host `127.0.0.1:8765`, so the server's loopback-only rule (no `RT_API_KEY` needed) still holds; jobs read only `/work` (`RT_ALLOWED_DIRS`) |

What leaves the machine:
- With the local pipeline (`RT_PIPELINE=local`, the default) audio and ASR never do. With
  `RT_PIPELINE=modal` the audio and the hint go to Modal (US storage) for the time of the job.
- Models are downloaded once (Hugging Face, the OpenAI CDN for the
  openai-whisper checkpoint, GitHub for llama.cpp) and then used offline.
- In **headless** mode the agent does the post-edit, so the transcript text goes to the agent's
  model provider like any other conversation text. **Model** mode keeps everything local.

Data at rest: each job folder keeps the extracted mp3, the upload (for multipart jobs), the
transcripts and the log until `DELETE /jobs/{id}?purge=true`. The diarization cache
(`~/.cache/rt-transcriptor/diar/`) holds only speaker timings and is not removed by a purge.

There is no TLS. To expose the service beyond the machine, set `RT_API_KEY`, bind with
`RT_HOST`, list the public name in `RT_ALLOWED_HOSTS`, and put a TLS reverse proxy in front.
