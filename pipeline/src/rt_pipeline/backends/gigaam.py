"""GigaAM-v4 (RNN-T, 238M, MIT): Russian with English insertions.

The model comes with its own Python code. That one file is pinned by its SHA-256 (it was read before
the pin was set), and it runs only in a child process without network (netlock.py), which is why this
backend is not offered on its own: `hybrid` starts it through `workers asr gigaam`.

Only the network itself is built from that file, without its transformers loader: that one needs
transformers < 5.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

from .. import netlock
from ..config import GIGAAM, GIGAAM_CODE_SHA256, SR
from ..util import pinned
from .torch_backends import split_long


def _load_code(path: Path):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != GIGAAM_CODE_SHA256:
        raise RuntimeError(f"{path.name} is not the reviewed file (sha256 {digest[:12]}...)")
    spec = importlib.util.spec_from_file_location("gigaam_modeling", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # its dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


class GigaAM:
    has_lid = False

    def __init__(self, device: str):
        folder = Path(pinned(GIGAAM))  # may download: before the network is taken away
        netlock.lock()
        code = _load_code(folder / "modeling_gigaam.py")

        import omegaconf
        import torch
        from safetensors.torch import load_file

        self.torch = torch
        cfg = omegaconf.OmegaConf.create(json.loads((folder / "config.json").read_text(encoding="utf-8"))["cfg"])
        for d in cfg.decodings.values():
            d.model_path = str(folder / Path(d.model_path).name)
        half = device == "cuda"
        cfg.encoder_autocast_dtype = "float16" if half else "float32"
        model = code.GigaAMDualASR(cfg)
        model.load_state_dict({k.removeprefix("model."): v for k, v in load_file(folder / "model.safetensors").items()})
        self.model = model.eval().to(device)
        if half:
            self.model.encoder.half()

    def transcribe(self, audio, lang, prompt):
        torch, words, times, offset = self.torch, [], [], 0.0
        # more than 30 s in one call gives garbage
        for piece in split_long(audio):
            wav = torch.as_tensor(piece, dtype=torch.float32, device=self.model._device).unsqueeze(0)
            n = torch.full([1], wav.shape[-1], device=wav.device)
            with torch.no_grad():
                enc, enc_n = self.model.forward(wav, n, None, future_context_ms=None)
                _, ws = self.model._decode(enc, enc_n, n, True)["e2e"][0]
            for w in ws or []:
                t = w.text.replace("⁇", "").replace("<unk>", "").strip()
                if t:
                    words.append(t)
                    times.append([t, round(offset + w.start, 2)])
            offset += len(piece) / SR
        return [{"text": " ".join(words), "times": times}]
