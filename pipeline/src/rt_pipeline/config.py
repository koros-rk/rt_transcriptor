"""Constants, environment defaults and pinned model revisions."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# torch and mlx/scipy each ship libomp on macOS; without this pyannote aborts with
# "OMP: Error #15" when both are loaded in one process. Not needed (and not wanted) elsewhere.
if sys.platform == "darwin":
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
# Fail fast instead of hanging forever on a stalled Hugging Face download.
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "20")
# pinned() is resolved per model, not per chunk, but child processes and pyannote still print
# "Fetching N files" bars; in a service log they bury the last lines the server reports as the error.
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

SR = 16000
TOKEN_VAR = "HF_TRANSCRIPTION_TOKEN"
DIAR_MODEL = "pyannote/speaker-diarization-community-1"

CACHE_DIR = Path(os.environ.get("RT_CACHE_DIR", Path.home() / ".cache" / "rt-transcriptor"))
DIAR_CACHE = CACHE_DIR / "diar"
PROMPTS = Path(__file__).resolve().parent / "prompts"

# Pinned Hugging Face model revisions (commit hashes validated on the eval set, 2026-12-05).
# Changing one means re-running the eval set before trusting the numbers.
MODEL_REVISIONS = {
    "pyannote/speaker-diarization-community-1": "3533c8cf8e369892e6b79ff1bf80f7b0286a54ee",
    "mlx-community/whisper-large-v3-turbo": "a4aaeec0636e6fef84abdcbe3544cb2bf7e9f6fb",
    "ai-sage/GigaAM-v4": "9fe3ebf50c9e0cce5eed60d546938632238b6a96",
    "ihnatov-yuri/parakeet-tdt-0.6b-v3-uk": "5c4bcfaca501587beaedfd23b72a678bf7194de1",
    # local LLMs for the "model" finishing mode
    "mlx-community/Qwen3.5-9B-MLX-4bit": "938d8919941c6e7efd3c7150eff7fe9d12afa631",
    "mlx-community/Qwen3.5-4B-MLX-4bit": "32f3e8ecf65426fc3306969496342d504bfa13f3",
    "mlx-community/gemma-3-12b-it-qat-4bit": "66fc51ef25778c03d33c4c8bc446973d062e73f4",
    "Qwen/Qwen3-14B-MLX-4bit": "ba63a5141812f9870287df53341123a71ba41433",
}

# Russian turns (backends/gigaam.py). The repository ships Python code: this is the reviewed file.
GIGAAM = "ai-sage/GigaAM-v4"
GIGAAM_CODE_SHA256 = "dc0b2b56e98c55dddcce2ec6400ea8df3958883a700c153a869577bcf4f52db8"

# openai-whisper checkpoints (Linux): name -> SHA-256 of the .pt file. openai-whisper
# itself verifies the file against the digest in its download URL; this pin makes an
# openai-whisper upgrade that changes the URL fail loudly instead of switching weights.
WHISPER_CHECKPOINTS = {
    "turbo": "aff26ae408abcba5fbf8813c21e62b0941638c5f6eebfb145be0c9839262a19a",
}
WHISPER_DIR = CACHE_DIR / "whisper"

# llama.cpp (Linux "model" mode): GGUF weights per alias and the server build.
# repo -> (commit, file); the build tag is pinned by the installer (sha256 of the release asset).
GGUF_MODELS = {
    "unsloth/Qwen3.5-9B-GGUF": ("3885219b6810b007914f3a7950a8d1b469d598a5", "Qwen3.5-9B-Q4_K_M.gguf"),
}
LLAMA_CPP_BUILD = "b13024"
LLAMA_CPP_DIR = CACHE_DIR / "llama.cpp"

# ASR / turn tuning (chosen on the eval set; see README)
MIN_TURN = 0.5         # s; shorter diarization turns are dropped (crosstalk, "угу")
SHORT_CHUNK = 4.0      # s; below this Whisper language-ID is unreliable -> use speaker prior
HALLU_MAX_DUR = 3.0    # s; generic phrases on chunks this short are treated as hallucinations
CONFIDENT_LID = 0.9    # language-ID probability above which a short chunk keeps its own language
SWITCH_LID = 0.98      # ...but to switch a short chunk away from a speaker's dominant language
DOMINANT_PRIOR = 0.6   # (prior >= this) LID must be at least this sure: "Добре" -> ru 0.95 happens
SURZHYK_PRIOR = 0.3    # a turn taken for Russian is checked by its words (words.py) when the speaker's
                       # Ukrainian prior is at least this; below it the speaker really speaks Russian
UK_MARGIN = 2          # ...and moves to Ukrainian with this many times more Ukrainian than Russian words
CONTEXT_LOGPROB = -0.8 # text Whisper is less sure of is not fed back to it as context
LOOP_MIN_WORDS = 10    # a text this long in which under LOOP_UNIQUE of the words are different is a
LOOP_UNIQUE = 0.25     # Whisper loop ("Погода. Погода. Погода. ...")
TERM_SIMILARITY = 0.8  # how close a fragment must sound to a term of --terms to become it (terms.py)
TERM_MAX_WORDS = 3     # ...a fragment is at most this many words
TERM_MIN_KEY = 5       # ...shorter phonetic keys are too easy to hit by chance and are not used
TERM_EXACT_LEN = 5     # ...keys up to this length must match exactly
TERM_SAID_KEY = 4      # a "= how it is said" form matched exactly may be this short ("сікл" -> SQL)
WIDE_TURN = 5.0        # s; Parakeet hears turns shorter than this with the speech around them (wide.py)
WIDE_SIDE = 6.0        # s; ...up to this much on each side (12 s gave the same)
WIDE_GAP = 3.0         # s; ...not across a longer silence
WIDE_MIN_WORDS = 5     # ...and the turn heard alone is kept if it has at least this many words
WIDE_KEEP = 0.5        # and the wide text has fewer than this share of them
UNCLEAR_WINDOW = 6     # unclear.py: of this many neighbouring words of a line ...
UNCLEAR_MIN_LOW = 2    # ... this many below UNCLEAR_P make the place unclear
UNCLEAR_P = {"parakeet": 0.8, "whisper": 0.8, "gigaam": 0.7}  # chosen on the test set, see docs/pipeline.md
LOW_LOGPROB = -1.5     # avg token logprob below which a short chunk's text is noise ("in", "с")

# Whisper language codes (language-ID / --lang / --langs). Checked up front: an unknown code in
# --langs ("uk,ua") is silently never chosen (LID has no such class), and --lang ua reaches
# mlx_whisper ("Unsupported language") only after diarization.
WHISPER_LANGS = frozenset("""
    en zh de es ru ko fr ja pt tr pl ca nl ar sv it id hi fi vi he uk el ms cs ro da hu ta
    no th ur hr bg lt la mi ml cy sk te fa lv bn sr az sl kn et mk br eu is hy ne mn bs kk
    sq sw gl mr pa si km sn yo so af oc ka be tg sd gu am yi lo uz fo ht ps tk nn mt sa lb
    my bo tl mg as tt haw ln ha ba jw su yue
""".split())
