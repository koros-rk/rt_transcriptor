"""Speaker diarization: pyannote community-1 in a child process, cached by audio hash."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from .audio import PipelineError
from .config import DIAR_CACHE, DIAR_MODEL, MODEL_REVISIONS, TOKEN_VAR
from .util import get_token, log, worker_cmd


def diarize(wav: Path, device: str, n: int | None, lo: int | None, hi: int | None,
            overlap: bool = False) -> list[tuple[float, float, str]]:
    """Run diarization in a separate process (torch must not share a process with MLX on
    macOS; a child also frees the memory). Results are cached per audio + model + version."""
    from importlib.metadata import PackageNotFoundError, version

    hsh = hashlib.sha1()
    with open(wav, "rb") as f:  # streamed: a 3 h wav is ~350 MB
        for block in iter(lambda: f.read(1 << 20), b""):
            hsh.update(block)
    try:
        pa_ver = version("pyannote.audio")
    except PackageNotFoundError:
        pa_ver = "?"
    # model + revision + pyannote version in the key: an upgrade must not reuse old turns
    tag = hashlib.sha1(f"{DIAR_MODEL}@{MODEL_REVISIONS[DIAR_MODEL]}|{pa_ver}".encode()).hexdigest()[:6]
    h = hsh.hexdigest()[:16] + f"-{n}-{lo}-{hi}-{tag}"
    cache = DIAR_CACHE / f"{h}.json"
    res = None
    if cache.exists():
        try:
            res = json.loads(cache.read_text(encoding="utf-8"))
            res["exclusive"], res["regular"]  # noqa: B018  (schema check)
            log("diarization: cached result")
        except (ValueError, KeyError, TypeError):
            log("diarization: cache entry unreadable, recomputing")
            res = None
    if res is None:
        # the token is needed only to download the gated pyannote model: not for a cached result,
        # and not offline, where the model comes from the local cache anyway
        token = get_token()
        if not token and os.environ.get("HF_HUB_OFFLINE") != "1":
            raise PipelineError(f"No Hugging Face token: set {TOKEN_VAR} (or HF_TOKEN).")
        out_json = wav.with_suffix(".diar.json")
        cmd = worker_cmd("diarize", str(wav), str(out_json), "--device", device)
        for flag, v in (("--speakers", n), ("--min-speakers", lo), ("--max-speakers", hi)):
            if v:
                cmd += [flag, str(v)]
        subprocess.run(cmd, check=True, env={**os.environ, **({"HF_TOKEN": token} if token else {})})
        res = json.loads(out_json.read_text(encoding="utf-8"))
        out_json.unlink(missing_ok=True)
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(res), encoding="utf-8")
        tmp.replace(cache)  # atomic: a killed run never leaves a truncated cache entry
    # exclusive: one speaker at a time (clean text); regular: overlapping speech kept
    return [tuple(t) for t in res["regular" if overlap else "exclusive"]]


def diarize_worker(wav: Path, out_json: Path, device: str, n: int | None, lo: int | None, hi: int | None) -> None:
    import soundfile as sf
    import torch
    from pyannote.audio import Pipeline

    token = os.environ.get("HF_TOKEN") or None  # None: offline, the model is cached
    log(f"diarization: {DIAR_MODEL} on {device}")
    pipe = Pipeline.from_pretrained(DIAR_MODEL, revision=MODEL_REVISIONS[DIAR_MODEL], token=token)
    pipe.to(torch.device(device))

    data, sr = sf.read(str(wav), dtype="float32", always_2d=True)
    audio = {"waveform": torch.from_numpy(data.T.copy()), "sample_rate": sr}
    kw = {k: v for k, v in {"num_speakers": n, "min_speakers": lo, "max_speakers": hi}.items() if v}

    t0 = time.time()
    out = pipe(audio, **kw)
    reg = getattr(out, "speaker_diarization", out)
    ann = getattr(out, "exclusive_speaker_diarization", None) or reg
    regular = sorted((float(t.start), float(t.end), str(spk)) for t, spk in reg)
    turns = [(float(t.start), float(t.end), str(spk)) for t, spk in ann]
    log(f"diarization done in {time.time() - t0:.0f}s, {len({s for *_, s in turns})} speakers")
    out_json.write_text(json.dumps({"exclusive": sorted(turns), "regular": regular}), encoding="utf-8")
