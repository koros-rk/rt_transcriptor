"""`rt-prefetch`: download the pinned models of this platform once, or check that they are cached.

    rt-prefetch            pyannote + the speech models (~4 GB; needs the HF token: pyannote is gated)
    rt-prefetch --llm      + the default local LLM for --mode model (~6 GB)
    rt-prefetch --check    exit 0 if everything above is cached (no network), 1 otherwise

Used by scripts/install.sh, scripts/install-linux.sh and the Docker image
(`docker compose -f docker/compose.yaml run --rm rt rt-prefetch --llm`). The llama.cpp binary is
not a model: the Linux installer downloads it, the Docker image builds it.
"""

from __future__ import annotations

import argparse
import os
import sys

from .config import DIAR_MODEL, GGUF_MODELS, GIGAAM, MODEL_REVISIONS, TOKEN_VAR, WHISPER_CHECKPOINTS, WHISPER_DIR

PARAKEET_UK = "ihnatov-yuri/parakeet-tdt-0.6b-v3-uk"
MAC_WHISPER = "mlx-community/whisper-large-v3-turbo"
MAC_LLM = "mlx-community/Qwen3.5-9B-MLX-4bit"
LINUX_LLM = "unsloth/Qwen3.5-9B-GGUF"


def plan(platform: str, llm: bool) -> list[tuple[str, str]]:
    """(kind, name) of every model to fetch: kind = hf | whisper | gguf."""
    items = [("hf", DIAR_MODEL), ("hf", PARAKEET_UK)]
    if platform == "mac":
        items.append(("hf", MAC_WHISPER))
        if llm:
            items.append(("hf", MAC_LLM))
    else:
        items += [("whisper", "turbo"), ("hf", GIGAAM)]
        if llm:
            items.append(("gguf", LINUX_LLM))
    return items


def cached(name: str) -> bool:
    """The pinned revision of a Hugging Face model is in the local cache (no network)."""
    from huggingface_hub import snapshot_download
    try:
        snapshot_download(name, revision=MODEL_REVISIONS[name], local_files_only=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def fetch(kind: str, name: str, token: str | None) -> str:
    if kind == "hf":
        from huggingface_hub import snapshot_download
        return snapshot_download(name, revision=MODEL_REVISIONS[name], token=token,
                                 local_files_only=name == DIAR_MODEL and not token)  # gated
    if kind == "gguf":
        from huggingface_hub import hf_hub_download
        rev, fname = GGUF_MODELS[name]
        return hf_hub_download(name, fname, revision=rev, token=token)
    import whisper  # openai-whisper (Linux only)
    url = whisper._MODELS[name]
    if url.split("/")[-2] != WHISPER_CHECKPOINTS[name]:
        raise RuntimeError(f"openai-whisper {name}: checkpoint URL is not the pinned one")
    path = WHISPER_DIR / url.split("/")[-1]
    if os.environ.get("HF_HUB_OFFLINE") == "1":  # --check: present is enough (hash checked on load)
        if not path.is_file():
            raise FileNotFoundError(path)
        return str(path)
    whisper._download(url, str(WHISPER_DIR), in_memory=False)  # sha256-checked by openai-whisper
    return str(path)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="rt-prefetch", description=__doc__.split("\n\n")[0])
    ap.add_argument("--llm", action="store_true", help="also the default local LLM (model mode)")
    ap.add_argument("--check", action="store_true", help="only check the local cache (offline); exit 1 if incomplete")
    a = ap.parse_args(argv)
    if a.check:  # before huggingface_hub is imported (it reads the variable once)
        os.environ["HF_HUB_OFFLINE"] = "1"

    from .platforms import get_platform
    from .util import get_token
    name = get_platform().name
    if a.check:
        token = None
    else:
        token = get_token()
        if not token and not cached(DIAR_MODEL):  # e.g. copied from another machine: no token needed
            sys.exit(f"rt-prefetch: no Hugging Face token ({TOKEN_VAR}): the pyannote model is gated. Accept its "
                     "terms on huggingface.co, then `hf auth login` or set the variable.")
    missing = 0
    for kind, model in plan(name, a.llm):
        try:
            print(f"   {model}: {fetch(kind, model, token)}", flush=True)
        except Exception as e:  # noqa: BLE001  (offline miss, auth, network)
            missing += 1
            print(f"   {model}: {'not cached' if a.check else 'FAILED'} ({type(e).__name__})", file=sys.stderr, flush=True)
    if missing:
        sys.exit(1)


if __name__ == "__main__":
    main()
