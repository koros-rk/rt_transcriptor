# NVIDIA check on Modal

`nvidia_check.py` answers plan P5 without owning an NVIDIA card: does the headless pipeline run on
CUDA, how fast, with what quality, and what would an hour of audio cost. It uses Modal's GPUs for
the minutes it needs and stores the results like a normal eval run.

**Leaves this machine:** the committed pipeline source, the 20 public eval samples (54 min of audio),
the pyannote model from the local Hugging Face cache. **Never:** `real01` (private interview; the
script refuses it), other recordings, tokens.

**Not covered:** model mode (llama.cpp with CUDA), and building the Docker image with `GPU=cuda`.

## Once: account and spending limit (the owner)

1. Sign up at modal.com. GPUs need a payment method on file even while the free credits last.
2. In *Settings → Usage & Billing* set the **spend limit** (charges after credits) to the lowest value.
3. Log in on this machine; the command opens a browser:
   ```bash
   uv run --no-project --with modal modal setup
   ```

## Run

One short sample first (the image is built on this run, several GB of packages):

```bash
uv run --no-project --with modal modal run deploy/modal/nvidia_check.py --only fl06_uk_en_2spk
```

Then all public samples on the cards to compare:

```bash
uv run --no-project --with modal modal run deploy/modal/nvidia_check.py --gpus L4,A10
```

Each line shows the time, RTF (processing time / audio time) and peak video memory; a line with `!`
is a log message that says part of the work did not run on the GPU. A function call is cut after
one hour. Results: `~/.cache/video-transcribe-eval/runs/modal-<gpu>/`.

Score, and compare with the validated AMD run:

```bash
uv run pipeline/eval/evaluate.py --run modal-l4 --score-only
uv run pipeline/eval/evaluate.py --compare p3-box-raw modal-l4 modal-a10
```

**Pass** (the gates of `docs/plan-linux-windows-gpu.md` §1): no failed sample, no `!` line, peak memory
≤ 8 GB, WER and language / speaker accuracy within 1 point of the AMD run.

## Clean up

```bash
uv run --no-project --with modal modal volume delete rt-nvidia-check
```

Status: written 2026-12-12 and tested without Modal (sample filter, what goes into the image, the
transcribe-and-save cycle on a Mac). **Not yet run on Modal.**
