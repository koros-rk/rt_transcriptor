"""Child-process entry points (python -m rt_pipeline.workers ...).

  diarize WAV OUT_JSON [--device D] [--speakers N] [--min-speakers N] [--max-speakers N]
  asr BACKEND IN_NPZ OUT_JSON      (used by the Hybrid router: Parakeet UK on the mac, GigaAM everywhere;
                                    OUT_JSON: [{text, words: [[word, p, model], ...],
                                    times: [[word, start_s], ...]}])
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import config  # noqa: F401  (sets env defaults before torch/mlx import)


def asr_worker(name: str, npz: Path, out: Path) -> None:
    import warnings

    import numpy as np
    # one "model-agnostic default max_length" UserWarning per turn (Parakeet TDT generate);
    # harmless, but hundreds of them fill the job log
    warnings.filterwarnings("ignore", message=".*model-agnostic default `max_length`.*")

    from .backends.hybrid import joined
    from .platforms import get_platform
    be = get_platform().make_backend(name)
    arrs = np.load(npz)
    # explicit order: arr_0, arr_1, ... as written by np.savez (not the zip listing order)
    res = []
    for i in range(len(arrs.files)):
        segs = be.transcribe(arrs[f"arr_{i}"], None, None)
        res.append(joined(segs))
    out.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("diarize")
    d.add_argument("wav", type=Path)
    d.add_argument("out_json", type=Path)
    d.add_argument("--device", default="cpu")
    d.add_argument("--speakers", type=int)
    d.add_argument("--min-speakers", type=int)
    d.add_argument("--max-speakers", type=int)
    a_ = sub.add_parser("asr")
    a_.add_argument("backend")
    a_.add_argument("npz", type=Path)
    a_.add_argument("out_json", type=Path)
    a = ap.parse_args()
    if a.cmd == "diarize":
        from .diarize import diarize_worker
        diarize_worker(a.wav, a.out_json, a.device, a.speakers, a.min_speakers, a.max_speakers)
    else:
        asr_worker(a.backend, a.npz, a.out_json)


if __name__ == "__main__":
    main()
