# Plan: rt-pipeline on Linux / Windows with AMD and NVIDIA GPUs

Status: v2.2 — QA-validated (go-with-changes applied), awaiting owner approval. Based on draft v2.1 (2026-12-06, incl. target box gfx1101 / CachyOS; QA addendum §7 [A1–A6]). v1 with the pipeline-QA changes applied (see
`QA-plan-linux-windows-2026-12-06.md`; markers like [H1] point to its findings). Needs owner approval.
Order: **Linux + AMD first**, then Linux + NVIDIA, then Windows (AMD, NVIDIA).

> **Update 2026-12-10 (owner decision): Windows is dropped.** No native Windows platform or installer,
> and Docker Desktop on Windows / WSL2 is not a supported target. Supported: macOS (native) and Linux,
> natively (systemd, `install-linux.sh`) or as the Linux Docker image (`docker/`, see
> [operations.md → Linux: Docker](operations.md#linux-docker)). The Windows parts below (columns,
> phase P6 and its status) are kept as the historical record only; the code they describe was removed.

## 1. Goal and acceptance

Run the same pipeline (headless + model modes), server and skill on Linux and Windows with
AMD (ROCm) and NVIDIA (CUDA) GPUs, with CPU as a slow fallback. The shared code (audio, turns,
language choice, filters, outputs, edits, local-edit guard, server, skill) stays one code base;
only the platform layer gets new backends.

Baseline [M5]: a mac run of the **same commit**. Both runs are scored on the Mac by the same
`pipeline/eval/evaluate.py` (`--score-only`). Today's mac reference under the current metric is
WER-tol 13.29 % without AMI.

| Criterion | Target (gate) |
|---|---|
| WER-tol without AMI, headless | ≤ mac + 0.5 pt |
| any single sample | not worse than mac by > 3 pt without an explained cause |
| per group (fleurs / uk-en-it / ru-en / real) | reported, not gated (1–8 samples per group) |
| language accuracy, speaker accuracy | ≥ mac − 1 pt |
| Whisper parity probe (P2a) [M6] | LID argmax and `pick_lang` agreement ≥ 97 %, Whisper word-diff ≤ 2 %, filter decisions differ on ≤ 1 turn per 50 |
| model mode (local LLM) | WER-tol ≤ raw ASR + 0.1 pt on the same platform (guard holds); numbers vs mac informational |
| speed (RTF, headless) | target set in P0 for the named box (mac M5 ~0.09); CPU fallback: no speed target [M9] |
| peak VRAM headless / model | ≤ 8 GB / ≤ 12 GB, device-level sampler minus idle baseline [M7] |
| peak host RAM (whole process tree) | ≤ 16 GiB on Linux / Windows (owner, 2026-12-06; the VM is stopped during tests) [A4] |
| CPU fallback | completes; WER-tol ≤ GPU run + 1 pt |
| mac | byte-identical transcripts and local edits after every refactor step |

## 2. Component mapping

| Component | mac (today) | Linux AMD (ROCm) | Linux NVIDIA | Windows AMD | Windows NVIDIA |
|---|---|---|---|---|---|
| Diarization: pyannote community-1 (torch) | MPS | torch ROCm (device `cuda` via HIP) | torch CUDA | torch ROCm-Windows (recheck in P6) → else CPU | torch CUDA |
| Language-ID + Russian turns: Whisper large-v3-turbo | mlx-whisper | **openai-whisper (PyTorch)** fp16 | openai-whisper fp16; faster-whisper optional later | openai-whisper (ROCm-Windows or CPU) | openai-whisper |
| Ukrainian/English turns: Parakeet TDT 0.6B v3 UK | transformers on MPS, child process | transformers, in-process | transformers CUDA, in-process | transformers ROCm-Windows / CPU | transformers CUDA |
| Local LLM ("model" mode): Qwen3.5 9B | mlx-lm 4-bit | **llama.cpp `llama-server`**, GGUF Q4_K_M, Vulkan default (HIP compared) | llama.cpp CUDA | llama.cpp Vulkan | llama.cpp CUDA |
| ffmpeg | Homebrew (8.1.2) | distro package (version recorded) | distro | winget / bundled | winget |

Why these choices:
- **openai-whisper.** It is the PyTorch original that mlx-whisper ports: same `detect_language`/`transcribe`, temperature fallback, `no_speech_prob`, `avg_logprob`. A mac probe (2026-12-06, 48 turns) showed 48/48 identical language decisions and a 0.4–1 % Whisper word diff [§5 of the QA report].
- **Parakeet UK** is already a torch backend (`HfTdt`).
- **llama.cpp** is the one LLM runtime for AMD + NVIDIA on Linux + Windows. It runs out-of-process (`llama-server`).

## 3. Architecture changes (shared code first, mac must stay byte-identical)

1. `platforms/base.py`:
   - add `vendor` (`apple|amd|nvidia|cpu`) and `torch_device`; `diar_device` defaults to `torch_device`;
   - `describe()` reports GPU name, gfx id / compute capability, VRAM, driver, ROCm/CUDA version, torch / openai-whisper / transformers / pyannote versions, **ffmpeg version**, **llama.cpp build tag**, model pins [L5];
   - `describe()` is also written into `result.json`.
2. Generic router `backends/hybrid.py`: `Hybrid(primary, alt, alt_langs, isolate, free_primary=None)` [M3].
   - `isolate=True`: today's mac child process via `worker_cmd("asr", …)`, with `free_primary=free_whisper`.
   - `isolate=False`: alt in-process. Any alt failure, including `torch.OutOfMemoryError`, logs, calls `empty_cache()`, and falls back to the primary for those turns, as the child path does today.
   - Log lines stay as today.
   - mac `Hybrid` becomes a thin wrapper and goes through the regression check.
3. `backends/openai_whisper_backend.py`: `TorchWhisper`.
   - `lang_probs`: `log_mel_spectrogram(n_mels=dims.n_mels)` → `pad_or_trim(N_FRAMES)` → `detect_language`, renormalised over `allowed`.
   - `transcribe`: `whisper.transcribe(language, initial_prompt, condition_on_previous_text=False, verbose=None, fp16=<gpu>)`.
   - `free()`: drop the model and `torch.cuda.empty_cache()`.
   - Load straight to the GPU in fp16 and drop the CPU copy (transient host-RAM peak) [A4]; same for HfTdt (`device_map=dev`; P1 note: needs `accelerate`, not in the lock, so P1 keeps `.to(dev)`; the host peak is ~2.4 GB, within the 16 GiB budget; revisit in P2a).
   - Checkpoint `turbo` loaded with `download_root = CACHE_DIR/"whisper"`. Its URL SHA-256 is recorded in `config.py` as the pin; the installer prefetches it; an offline load test [M2].
4. `llm/llamacpp.py`: `LlamaCppLLM` implementing `LocalLLM`, plus a manager [H2].
   - Server flags: `llama-server -m <gguf> --host 127.0.0.1 --port <free> --api-key-file <0600 file with a random key> -c 8192 --parallel 1 -ngl 999 --jinja --reasoning-budget 0`.
   - Requests: `chat_prompt` via `/apply-template` (`chat_template_kwargs.enable_thinking=false`); `stream` via SSE `/completion` with `temperature 0`, `top_k 1`, `seed 0`, `n_predict = max_tokens`, `cache_prompt true`.
   - **`stream()` re-splits pieces at newlines** so the `local_edit` repetition guard (`piece.endswith("\n")`) keeps working; the token count comes from `tokens_predicted`.
   - The server is a child of the pipeline process (same process group: a job SIGTERM via `killpg` stops it). Readiness via `/health` with a timeout; stderr goes to the job log.
   - `peak_memory_gb()` = sampled VRAM of the server process.
   - GGUF pinned: `unsloth/Qwen3.5-9B-GGUF@3885219b6810b007914f3a7950a8d1b469d598a5`, file `Qwen3.5-9B-Q4_K_M.gguf`.
   - `local_edit.py` unchanged.
5. `platforms/linux.py` (+ `windows.py`): a real `LinuxPlatform` with profiles `rocm | cuda | cpu`.
   - Detection: `torch.version.hip` → rocm; `torch.version.cuda` and `cuda.is_available()` → cuda; else cpu. `RT_GPU_PROFILE` overrides.
   - A GPU visible to the OS while the profile is `cpu` (wrong extra or driver) → a loud warning in `describe()` and the job log.
   - `free_asr_memory()` = `torch.cuda.empty_cache()`.
   - Stays `implemented=False` (development behind `RT_EXPERIMENTAL_PLATFORM=1`) until P2b passes; the `TorchHybrid`/`HfWhisper` experimental route is then removed.
6. Workers: the mac-only ASR child isolation stays; on Linux there is no child for ASR. Diarization stays a child process everywhere (memory release, crash isolation).
7. Shared-code clean-ups, each behind the mac byte-identity gate [M4]:
   - `KMP_DUPLICATE_LIB_OK` only on darwin;
   - `get_token()` on Linux/Windows: env → `$HF_HOME/token` → `~/.config/rt-transcriptor/env` (also the systemd `EnvironmentFile`), no `zsh` probing;
   - the device is passed explicitly from the platform;
   - help texts.

## 4. Dependencies and lock

- One `pipeline/pyproject.toml`, universal `uv.lock`, platform deps by markers.
- Extras `rocm` / `cuda` declared conflicting (`[tool.uv] conflicts`). Each has an `explicit = true` index (`https://download.pytorch.org/whl/rocm7.14` or `rocm10.0`; `.../cu132`). `[tool.uv.sources]` routes **torch and torchaudio** per extra [M1]. mac keeps PyPI torch.
  - torch 2.15.0 exists on all three indexes; torchaudio 2.11.1 on ROCm.
  - torch-ROCm pulls the ROCm user space from pip (`rocm[device-all,libraries]==7.14.*`), so the host needs only the amdgpu driver and render/video groups.
  - Index for the target box (gfx1101, no system ROCm) [A1/A2]: **rocm7.14** (maintained 7.14.x line, native `rocm-sdk-device-gfx1101`), **rocm10.0** as the day-1 alternative if the runtime fails on kernel 7.3. `HSA_OVERRIDE_GFX_VERSION` is a last resort only (gfx1101 is native).
- **triton** [H1]: openai-whisper requires PyPI `triton` on Linux x86_64; torch-ROCm requires `triton-rocm` (same `triton` package). Drop openai-whisper's triton requirement for the rocm profile via `override-dependencies` and verify after install.
- **torchcodec** [M1]: no ROCm build exists. Day-1 check that `import pyannote.audio` works with the PyPI build next to ROCm torch (our diarization passes an in-memory waveform). Otherwise override it out for rocm.
- New deps: `openai-whisper==20250625` (Linux/Windows markers; sdist, built at install).
- llama.cpp binaries are not Python deps. The installer downloads a **pinned `bNNNNN` tag** (not `releases/latest`, which today points to a tag without binaries) and verifies the asset's API `digest` sha256 [L1].
  - Assets: `ubuntu-vulkan-x64`, `ubuntu-rocm-10.0-x64`, `ubuntu-cuda-13.5-x64`, `win-vulkan-x64`, `win-rocm-10.0-x64`, `win-cuda-13.5-x64` (+ cudart).
  - Vulkan needs `mesa-vulkan-drivers` (`vulkaninfo --summary`).
  - Path in `RT_LLAMA_SERVER`.
- The installer always passes the detected extra: Linux without an extra would pull CUDA torch plus ~3 GB of nvidia wheels onto an AMD box.
- After locking, check:
  - the mac lock entries are unchanged;
  - `uv sync --locked --extra rocm` then `uv pip check`;
  - `python -c "import torch, triton; print(torch.version.hip, triton.__file__)"`.
- Disk: models ~12 GB, venv 6–10 GB (ROCm torch wheel alone 1.65 GB plus SDK libs), uv cache about the same: plan ≥ 35 GB free.
- Windows AMD: the rocm7.14 index already carries `rocm_sdk_core … win_amd64`; recheck AMD torch-Windows wheels and Python tags in P6 [L3].

## 5. Phases

| Phase | Where | Work | Done when |
|---|---|---|---|
| P0 Prep | — | owner gives the machine details (§8) and approves the egress list: HF (pyannote gated, Parakeet UK, GGUF), OpenAI CDN (Whisper), GitHub (llama.cpp), download.pytorch.org, PyPI. Token set by the owner on the box (`hf auth login`), never on a command line or in chat. Public eval samples (99 MB) copied; `real01` only with consent, deleted after [M8] | ssh works; `rocminfo` gfx id, `amd-smi`/`rocm-smi` output, kernel/driver, ffmpeg version known; RTF target fixed |
| P1 Shared refactor | mac | §3 items 1–4 and 7 behind interfaces; mac Hybrid on the generic router; set up `pipeline/tests` (pytest dev group, offline) [L4] | mac fl05 + real01 transcripts and model-mode edits byte-identical; unit tests pass (router, TorchWhisper fields, LlamaCppLLM with a fake server, platform detection) |
| **P2a Linux AMD smoke (go/no-go)** | Linux AMD | uv-managed Python 3.13 (not system 3.14); GPU smoke (`torch.version.hip`, `gcnArchName == gfx1101`, fp16 matmul); `ldd llama-server` (Vulkan prebuilt on Arch) [A1–A3]; extras + lock (triton/torchcodec handling), `LinuxPlatform(rocm)`, `--platform-info`, install checks; one diarization on ROCm; TorchWhisper + HfTdt on one chunk; **parity probe** (`qa/plan_probe`: mac reference chunks → `step_b_torch.py` → `analyze.py`) [M6] | all checks green; parity gates of §1 met; else fall back to CPU diarization and decide |
| P2b Linux AMD headless eval | Linux AMD | eval run **twice**: (a) with the mac diarization cache copied (isolates ASR/LID drift), (b) clean cache (full pipeline); VRAM sampler [M7]; RTF; CPU fallback run | §1 gates met; per-sample table and LID diff (`--debug`) reviewed |
| P3 Linux AMD model mode | Linux AMD | `llama-bench` Vulkan vs HIP; LlamaCppLLM; Qwen3.5 9B GGUF | model-mode eval ≤ raw + 0.1 pt; VRAM within §1; guard stats (rejected / parse-fail) comparable to mac |
| P4 Linux service | Linux AMD | `scripts/install-linux.sh`: bash, uv, ffmpeg (+ mp3lame) check, GPU/profile detection, prefetch of all models incl. Whisper and GGUF, llama.cpp pinned download, `HF_HUB_OFFLINE` probe, `systemctl --user` unit with `EnvironmentFile`, `MemoryHigh=15G`/`MemoryMax=16G`, linger (owner, sudo once), MCP registration; no pacman/sudo calls, only checks [A4–A6] | install twice idempotent; HTTP + MCP tests from the server QA pass on Linux; job cancel kills pipeline, workers and llama-server; skill deploy section for Linux |
| P5 Linux NVIDIA | Linux NVIDIA (**headless passed 2026-12-12** on rented L4 and A10: WER as on AMD, 5.2 GiB; `deploy/modal/README.md`. Open: model mode with llama.cpp CUDA, the Docker image with `GPU=cuda`) | `cuda` extra, llama.cpp CUDA, optional faster-whisper | P2a/P2b gates met |
| P6 Windows (**dropped 2026-12-10**) | Windows AMD, then NVIDIA (machines needed) | torch ROCm-Windows / CUDA; server process handling (`CREATE_NEW_PROCESS_GROUP` + job object, `_is_pipeline` without `ps`, `.venv\Scripts\*.exe`); paths; token lookup; `install.ps1` (Task Scheduler / NSSM) | eval gates met; service tests pass |

Each phase ends with: eval table (scored on the Mac), QA pass on the diff, owner approval, merge.

### P1 status (2026-12-06, mac)

- Done: `Platform.vendor` / `torch_device` / `describe(full=True)` (GPU, packages, ffmpeg, pins; also in `result.json` as `environment`); `backends/hybrid.py` (mac = `mac_hybrid()`, isolated); `backends/openai_whisper_backend.py` (`TorchWhisper`, checkpoint pinned in `config.WHISPER_CHECKPOINTS`); `llm/llamacpp.py` (`LlamaServer`, `LlamaCppLLM`) and `gpu_mem.py` (device-wide VRAM peak sampler); `KMP_DUPLICATE_LIB_OK` only on darwin; `get_token()` off-mac reads `~/.config/rt-transcriptor/env` instead of zsh; `pipeline/tests` (pytest, offline).
- `LinuxPlatform` wiring (profiles, `make_backend` via the generic `Hybrid`, `load_llm` via `LlamaCppLLM`) is P2a / P3.

### P2a status (2026-12-06, Linux AMD box: RX 7800 XT gfx1101, CachyOS kernel 7.3.6, no system ROCm)

Verdict: **go**. All P2a checks green.

| Check | Result |
|---|---|
| install | `uv sync --locked --extra rocm --managed-python -p 3.13`: 2.5 min; torch 2.15.0+rocm7.14, HIP 7.14, rocm-sdk 7.14.1 from pip |
| GPU smoke | `gcnArchName` gfx1101, 16 GB; fp16 matmul 22 TFLOPS, finite; `import triton` → triton-rocm 3.9.0 |
| torchcodec | PyPI build does not load next to ROCm torch (expected); pyannote imports and works (in-memory waveform) |
| `uv pip check` | 1 expected finding: openai-whisper's `triton` (dropped by override; the module comes from triton-rocm) |
| diarization on ROCm | fl05: 3 s on GPU vs 60 s on CPU; 98.9 % frame agreement GPU vs CPU |
| end-to-end fl05 (hybrid, in-process) | 24 s wall; peaks: host RSS 4.9 GiB, VRAM 6.7 GiB incl. 1.5 GiB desktop baseline; text 98.7 % word-identical to the mac reference, same language per utterance |
| parity probe (48 turns, TorchWhisper, 2 runs identical) | LID argmax 48/48, `pick_lang` 48/48, word diff 0.37 %, filter decisions 0/48 differ |
| llama.cpp b13024 `ubuntu-vulkan-x64` | sha256 verified; `ldd` clean; sees the GPU through RADV (16 GB) |

Findings fixed on the way:
- `TorchWhisper`: `model.half()` breaks openai-whisper's fp32 LayerNorm on ROCm (dtype error; MPS tolerated it) → fp16 weights with fp32 LayerNorms (numerically openai-whisper's own fp16 path).
- `LlamaServer`: a random key starting with `-` was read as a flag → hex key, now passed via a 0600 `--api-key-file` (not visible in `ps`).
- Trap: a plain `uv run` / `uv sync` without `--extra rocm` silently swaps in the generic CUDA torch → the Linux platform now logs a warning when a GPU is present but torch cannot use it; tooling on the box calls `.venv/bin/...` directly. The installer (P4) must always pass the extra.

Open for P2b / later:
- The venv is 18 GB: torch-ROCm requires `rocm[device-all]` (kernels for ~25 GPU families, ~200 MB each). Option: override to `rocm[libraries]` plus the detected `device-gfxNNNN` extra.
- The ROCm runtime wheels are served from `repo.amd.com` (linked from the PyTorch index): add it to the egress list.
- Whisper LID/ASR on ROCm is ~1.2-1.4x slower than MLX on the M5 (SDPA uses the math path). P2b: `TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL=1` gives the same text; speed not yet measured.
- Parakeet loading via `device_map` (needs `accelerate`): not needed so far (host RSS peak 4.9 GiB).

### P2b status (2026-12-06, same box, commit 8390871 + this phase)

Verdict: **pass, with one explained per-sample exception**. Linux headless is enabled (`implemented = True`);
model mode (llama.cpp) stays behind `RT_EXPERIMENTAL_PLATFORM=1` until P3; Windows stays off (P6).

Runs (21 samples, 69 min audio, all scored on the Mac with `evaluate.py --score-only`):
mac baseline `p2b-mac`, box (a) `p2b-box-a` with the mac diarization reused, box (b) `p2b-box-b`
clean cache (diarization on ROCm), CPU fallback `p2b-box-cpu` (4 samples). The extracted and
preprocessed PCM is identical on both machines (21/21; only the wav header differs between
ffmpeg 8.1 and 9.1), so (a) isolates ASR/LID.

| Gate | mac | box (a) | box (b) | Result |
|---|---|---|---|---|
| WER-tol without AMI | 13.29 % | 13.55 % (+0.26) | 13.64 % (+0.35) | pass (≤ +0.5) |
| language / speaker accuracy, no AMI | 100.0 / 98.71 | 100.0 / 98.71 | 100.0 / 98.71 | pass |
| single sample > 3 pt worse | – | cs01 +3.2, cs04 +4.1 | same | explained, see below |
| peak VRAM over idle (headless) | – | 5.04 GiB | 5.15 GiB | pass (≤ 8 GB) |
| peak host RSS, process tree | – | 4.9 GiB | 4.8 GiB | pass (≤ 16 GiB); CPU fallback 7.8 GiB |
| RTF (all / real01 15 min) | 0.076 / 0.05 | 0.125 / 0.068 | 0.178 | no P0 target; proposed ≤ 0.2 (short files are dominated by ~15 s model load) |
| CPU fallback (4 samples) | – | – | – | completes; WER-tol equal to GPU (49/49 segments identical) |

LID / filter review (`--debug`, 367 segments mac vs box (a)): language 0 differ, filter decisions
0 differ, text 12 differ; max |Δp| 0.074.

The cs01 / cs04 exception: Russian turns with English phrases where the turn is decoded with
the same-speaker context prompt (`context=True`). Without the prompt, mac and box are identical
on 22/22 Whisper turns of both samples; with the identical prompt (same token ids, 20/20) greedy
decoding forks at a near-tie (e.g. MLX keeps "of the reconstruction effort", PyTorch writes
"о фрагменте реконструкции"). PyTorch is self-consistent: GPU fp16 = GPU fp32 = AOTriton
attention = CPU. MLX's fp16 numerics are the odd one out, so this is an implementation
difference on fragile code-switched turns, not a ROCm defect. Groups other than ru-en are at
mac level (ru-en: 14.8 → 16.8 %). Option for later (needs a mac re-baseline): `context=False`
for Russian turns.

### P3 status (2026-12-06, same box)

Verdict: **pass**. Linux model mode is enabled (no experimental flag needed).

- llama.cpp `b13024` Vulkan (RADV), Qwen3.5 9B Q4_K_M GGUF (pinned commit): `llama-bench` pp2048 1881 tok/s,
  tg256 89 tok/s. The HIP build was not compared: it needs the ROCm 10 runtime, which is not on the box
  (no sudo), and Vulkan is fast enough.
- `LlamaCppLLM` against the real server: the chat template is byte-identical to the mac MLX path
  (Qwen3.5, thinking off); greedy output deterministic; server stops with the job (no leftovers).
- Model-mode eval, 20 public samples (real01 already deleted), mac diarization reused; raw ASR
  byte-identical to the P2b run:

| | raw WER-tol (no AMI) | model mode | Δ | edited lines | pairs / rejected | parse fails | LLM time (sum) |
|---|---|---|---|---|---|---|---|
| mac (MLX) | 10.45 % | 10.28 % | −0.17 | 57 | 285 / 190 | 0 | 251 s |
| box (llama.cpp Vulkan) | 10.79 % | 10.63 % | −0.16 | 54 | 328 / 237 | 0 | 91 s |

  Gate ≤ raw + 0.1 pt: pass. Peaks in model mode: VRAM 5.6 GiB over idle (≤ 12 GB), host RSS
  8.2 GiB (≤ 16 GiB). Per-sample changes stay within ±1.4 pt on both platforms.
- `peak_gb` of the llama.cpp runtime is now the rise over the device level at load (other
  processes and the desktop excluded). `out_tokens` counts stream pieces, which on llama.cpp are
  re-split at newlines, so it reads ~20 % higher than the mac count; informational only.
- Eval setup note: an alternate `RT_CACHE_DIR` must also contain `llama.cpp/` (the server binary lives
  under the cache dir); without it the local edit fails and the raw transcript is kept, as designed.

### P4 status (2026-12-06, same box)

Verdict: **pass**; one owner step left (linger).

- `scripts/install-linux.sh` (bash, no sudo, only checks): uv / ffmpeg (+ libmp3lame warning) / curl;
  GPU profile detection (amdgpu vendor + `/dev/kfd` → rocm, `nvidia-smi` → cuda, else cpu; `--gpu`
  override); render/video group check; disk check; `uv sync --locked --no-dev --extra <profile>`
  (never without the extra); torch-sees-GPU check; prefetch of pyannote, Parakeet UK, the openai-whisper
  checkpoint (sha256 from the pinned URL) and the GGUF; llama.cpp `b13024` Vulkan asset with the
  sha256 pinned in the script, `ldd` and `--list-devices` checks; `HF_HUB_OFFLINE` probe; systemd user
  unit (`EnvironmentFile=~/.config/rt-transcriptor/env` mode 600, `MemoryHigh=15G`, `MemoryMax=16G`,
  `TimeoutStopSec=40`, `Restart=on-failure`); linger check with the owner command; skill link; MCP
  registration.
- Run twice on the box: first 55 s (envs present), second 7 s; unit and env file unchanged
  (md5), 700/600 permissions.
- Service checks (temporary `RT_API_KEY`, removed afterwards), all pass: /health open; 401 without key
  (REST and `/mcp/`); 421 foreign Host; 403 foreign Origin; 403 path outside `RT_ALLOWED_DIRS`; upload
  job done; transcript; edit-request; `POST /edits` applied and visible; from-path model-mode job
  done and edited by qwen3.5-9b; **cancel during ASR and during the local LLM: job cancelled, no
  rt-transcribe / worker / llama-server process left**; MCP over HTTP (tools, `platform_info` = linux,
  error detail `HTTP 403: …`) and stdio (`rt-mcp` → `list_jobs`).
- Skill: deploy.md has a Linux section, SKILL.md covers systemd and the implemented platforms; README
  platform table updated.
- Owner: `sudo loginctl enable-linger $USER` so the service starts at boot without a login.
- The claude CLI is not installed for the box user, so `--mcp` / `--skill` were not exercised there
  (same code as the mac installer).

### P6 status (2026-12-06): Windows 10/11 support written, not validated on hardware

**Dropped on 2026-12-10:** `platforms/windows.py`, `scripts/install-windows.ps1` and the Windows
branches were removed; the notes below describe the removed code.

No Windows machine was available, so this phase was built by code review and tests that run the
Windows branches on macOS/Linux; **the gate (a real run) is still open**.

- Process tree: `server/src/rt_server/proc.py`. POSIX unchanged (own session, SIGTERM → SIGKILL to
  the group). Windows: the pipeline is started as `python.exe -m rt_pipeline.cli` (not the
  `rt-transcribe.exe` launcher, whose python child would escape) with `CREATE_NEW_PROCESS_GROUP |
  CREATE_NO_WINDOW` and put into a Job Object with KILL_ON_JOB_CLOSE: cancel / timeout / server
  death end the whole tree (workers, ffmpeg, llama-server); fallback `taskkill /T /F`. ctypes
  structure layout checked against the Windows x64 sizes (64 / 48 / 144 bytes).
- Encoding: every text file read/write and tool-output decode is explicit UTF-8 (AST scan: 0
  left); Windows processes run with `PYTHONUTF8=1` and UTF-8 stdout/stderr (Cyrillic in logs and
  JSON would otherwise fail under cp1252, e.g. the Parakeet worker's output).
- Paths: venv `Scripts\` and `.exe`; settings `%APPDATA%\rt-transcriptor\env` (BOM-tolerant),
  data `%LOCALAPPDATA%\rt-transcriptor`; no console windows for helper commands.
- Lock: `--extra cuda` resolves `torch 2.15.0+cu132` / `torchaudio 2.11.1+cu132` win_amd64; no
  extra → CPU torch; dry-run install for the Windows x64 target resolves all 115 packages.
  No Windows torch-ROCm 2.15 exists (AMD's repo has 2.9.1 only): AMD/Intel GPUs on Windows run the
  speech models on CPU, the local LLM on the GPU via llama.cpp Vulkan.
- `scripts/install-windows.ps1` (PowerShell 5.1-compatible, no admin): checks, GPU detection,
  locked envs, prefetch, llama.cpp `b13024` (CUDA 13.5 + cudart or Vulkan, sha256 pinned),
  settings file, scheduled task at logon (restart ×3; fallback Startup shortcut), skill junction,
  MCP registration. Not executed (no PowerShell here): checked by a static checker (bracket
  balance, here-strings, no PS7-only syntax, no reassigned ValidateSet parameters, no trailing
  continuation whitespace) and a line-by-line review, which found and fixed: array flattening of
  the Vulkan asset list, a ValidateSet parameter reassigned, a second server instance holding
  the port.
- `WindowsPlatform.implemented` stays False; the service runs with `RT_EXPERIMENTAL_PLATFORM=1`.
- Tests: server 15 (Job Object layout, Windows tree with fake job / taskkill fallback, popen
  flags, launcher env + log rotation, env-file parser, pipeline argv, the real worker cancelling a
  stub pipeline with a grandchild on POSIX), pipeline 24 (Windows config dir + BOM token, Windows
  profile). Regression: mac fl05 byte-identical; mac live cancel leaves no process; Linux box
  service checks (REST, auth, model mode, cancel, MCP) all pass on the new code.
- To validate (QA on a Windows machine): installer run twice; `/health`; fl05 headless + model
  mode; cancel during ASR and during the local LLM leaves no python / llama-server process; task
  stop kills a running job's tree; no console window flashes; Cyrillic file names and logs.

## 6. Test plan

- **Regression (every PR):** mac byte-identical check (fl05, real01, model-mode edits).
- **Unit (offline):**
  - router: fake backends, routing, in-process fallback on alt failure/OOM, prefetch order, `free_primary` called;
  - TorchWhisper segment fields;
  - LlamaCppLLM: SSE parsing, newline re-split and guard firing, server lifecycle with a fake `http.server`, timeout, cleanup on SIGTERM;
  - platform detection with env overrides.
- **Install checks:**
  - `uv pip check`;
  - torch/triton/hip import line;
  - `import pyannote.audio`;
  - offline load of every pinned model (`HF_HUB_OFFLINE=1`, Whisper from `CACHE_DIR/whisper`, GGUF);
  - `vulkaninfo --summary`;
  - llama-server `/health`.
- **Target machine:**
  - `--platform-info`;
  - parity probe;
  - one short sample;
  - full eval ×2 (P2b);
  - error paths: no GPU visible, wrong extra → loud cpu profile, VRAM exhaustion, llama-server failing to start, killed job leaving no orphans;
  - VRAM peaks via the device sampler (`amd-smi metric --mem-usage --json` / `rocm-smi --showmeminfo vram --json` / `nvidia-smi`, 0.5 s) minus the idle baseline, plus per-stage `max_memory_reserved` logs;
  - a 70-min file once.
- **Comparison:** per-sample WER table Linux vs mac (both scored on the Mac); language-ID decision diff from `--debug`.

## 7. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| pyannote 4.2 / lightning on ROCm torch | diarization blocked | P2a day-1; pin combination; CPU diarization fallback |
| `triton` clash (openai-whisper vs triton-rocm) [H1] | silently broken ROCm triton | override for rocm; import check after install |
| torchcodec missing for ROCm [M1] | pyannote import error | in-memory waveform; override if the import fails |
| llama-server without `-c` / thinking off [H2] | KV-cache VRAM blow-up; reasoning text breaks parsing | fixed flag set; unit test on the request body |
| SSE piece granularity [H2] | repetition guard never fires (runaway output) | newline re-split in `stream()`; unit test |
| Bundled ROCm 7.14 runtime vs upstream kernel 7.3 KFD (target box) | torch sees no GPU / faults | P2a smoke; rocm10.0 index next; then CPU diarization + Vulkan LLM; `HSA_OVERRIDE_GFX_VERSION` last resort |
| Host RAM ~10 GiB free (VM running) | OOM-killer hits the job or the VM | load-to-device, RSS gate, cgroup `MemoryMax` on the unit [A4] |
| openai-whisper LID/text drift on ROCm fp16 | WER drift | parity probe gate in P2a (mac probe: 48/48 LID, ≤ 1 % words); thresholds unchanged unless the probe fails |
| ffmpeg version differences (`dynaudnorm`) | ASR input drift; diarization cache misses | record the version; eval (a)/(b) split shows the effect |
| Parakeet fp32 + Whisper fp16 in one process on small cards | OOM | sequential stages, `empty_cache`, in-process fallback; fp16 Parakeet only after a WER check |
| Qwen3.5 slow on HIP in llama.cpp | slow model mode | Vulkan default; bench both |
| Windows ROCm torch maturity | Windows AMD delayed | separate profile/pins; recheck in P6 |
| Two torch variants in one lock | lock complexity | conflicting extras, explicit indexes, `uv lock --check` on mac |
| Egress / private data on a remote box | privacy | P0 egress list approved; `real01` only with consent; token set by the owner; transcripts scored on the Mac |

## 7a. Target machine (P0, collected 2026-12-06 over SSH)

| Item | Value | Consequence |
|---|---|---|
| OS | CachyOS (Arch-based), kernel 7.3.6 | pacman, systemd; no Ubuntu-specific packages |
| CPU / RAM | i5-12400F (12 threads) / 31 GiB, ~10 GiB available at survey time (a VM was running) | RAM budget ≤ 16 GiB (owner stops the VM during tests); measure peaks; CPU fallback would be slow |
| GPU | Radeon RX 7800 XT (Navi 32, **gfx1101**, RDNA3), **16 GiB VRAM** (1.4 GiB used at idle) | VRAM targets of §1 fit; gfx1101 = RDNA3 consumer card: check ROCm support on day 1, `HSA_OVERRIDE_GFX_VERSION=11.0.0` as fallback |
| ROCm | **not installed** (no /opt/rocm, no rocm packages); `/dev/kfd` present and accessible, user in `video`/`render` | use PyTorch ROCm wheels (they bundle the HIP runtime, need only the amdgpu/KFD kernel driver) |
| Vulkan | RADV (Mesa 26.3.1), Vulkan 1.4 | llama.cpp **Vulkan** works without ROCm → default LLM backend; HIP build only if ROCm gets installed |
| sudo | no passwordless sudo | everything user-space (uv, venvs, prebuilt llama.cpp, `systemctl --user`); system packages only via the owner |
| Tools | uv ✓, ffmpeg ✓, git ✓, gcc ✓, cmake ✗; system Python 3.14 | uv-managed Python 3.13 (as on mac); prebuilt llama.cpp release (no build) |
| Disk | 259 GiB free | enough |
| Access | SSH from the mac (LAN only), a dedicated user without sudo | runs driven from the mac |

## 8. Needed from the owner

| # | Item | Status |
|---|---|---|
| 1 | Linux AMD machine details and SSH access | done (§7a) |
| 2 | Private interview `real01` may be copied to the box for the eval (deleted afterwards) | **yes** (owner, 2026-12-06) |
| 3 | The ~12.6 GiB VM process | **owner stops it during tests** (2026-12-06) |
| 4 | Approve the egress list of P0 (HF, OpenAI CDN, GitHub, download.pytorch.org, PyPI) | approved 2026-12-06 |
| 5 | Hugging Face token on the box | **done** 2026-12-06: copied at the owner's request from the mac (`~/.cache/huggingface/token`, mode 600, read-only role); pyannote community-1 access verified (HTTP 200) |
| 6 | Optional: system ROCm (sudo) only to benchmark llama.cpp HIP vs Vulkan | not needed |
| 7 | Later: an NVIDIA (Linux) machine for P5 (Windows / P6 dropped 2026-12-10) | later |

## 9. Sources (checked 2026-12-06)

- PyTorch indexes `whl/rocm7.14`, `whl/rocm10.0`, `whl/cu132`: torch 2.15.0 present (cp312/cp313; cu132 also win_amd64). torchaudio 2.11.1+rocm7.14. No torchcodec on ROCm indexes (403). `rocm-sdk-device-gfx*` list.
- PyPI `openai-whisper` 20250625 metadata (triton marker). pyannote-audio 4.2.0 metadata (torchcodec ≥ 0.7, torchaudio ≥ 2.8).
- GitHub API `ggml-org/llama.cpp` release b13024 assets + digests; `releases/latest` → v1.1.1 (no binaries).
- HF API `unsloth/Qwen3.5-9B-GGUF` (sha 3885219b…, not gated).
- v1 research links (AMD PyTorch on Windows, CTranslate2 ROCm, pyannote on ROCm, llama.cpp ROCm vs Vulkan, whisper.cpp) remain valid background.
