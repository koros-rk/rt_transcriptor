"""GigaAM-v4 (RNN-T, 238M, MIT): Russian with English insertions.

The model comes with its own Python code. That one file is pinned by its SHA-256 (it was read before
the pin was set), and it runs only in a child process without network (netlock.py), which is why this
backend is not offered on its own: `hybrid` starts it through `workers asr gigaam`.

Word confidence: the probability of every token at the moment greedy decoding chose it.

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
        from ..confidence import pack, sentencepiece_words
        from ..confidence_hooks import enabled

        torch, m = self.torch, self.model
        head, dec = m.heads["e2e"], m.decodings["e2e"]
        words, times, offset = [], [], 0.0
        for piece in split_long(audio):  # more than 30 s in one call gives garbage
            wav = torch.as_tensor(piece, dtype=torch.float32, device=m._device).unsqueeze(0)
            n = torch.full([1], wav.shape[-1], device=wav.device)
            with torch.no_grad():
                enc, enc_n = m.forward(wav, n, None, future_context_ms=None)
                enc = enc.to(next(head.parameters()).dtype)
                _, tokens, frames = dec.decode(head, enc, enc_n)[0]
                probs = self._probs(head, enc, tokens, frames)
            pieces = [dec.tokenizer.id_to_str(t) for t in tokens]
            shift = len(piece) / SR / max(int(enc_n[0]), 1)
            starts, k = [], 0
            for i, p in enumerate(pieces):  # the first frame of every word, as sentencepiece_words groups them
                if p.startswith("▁") or i == 0:
                    starts.append(frames[i] * shift)
            grouped = sentencepiece_words(pieces, probs)
            if len(grouped) != len(starts):  # a word of only "▁": drop the times rather than misplace them
                starts = [starts[0]] * len(grouped) if starts else []
            for (w, p), t in zip(grouped, starts):
                w = w.replace("⁇", "").replace("<unk>", "").strip()
                if w:
                    words.append((w, p))
                    times.append([w, round(offset + t, 2)])
            offset += len(piece) / SR
        seg = {"text": " ".join(w for w, _ in words), "times": times}
        if enabled() and words:
            seg["words"] = pack(words, "gigaam")
        return [seg]

    def _probs(self, head, enc, tokens: list[int], frames: list[int]) -> list[float]:
        """Probability the model gave each emitted token at the moment it emitted it (greedy decoding
        replayed: same frames, same prediction-network states)."""
        torch = self.torch
        x = enc.transpose(1, 2)[0]
        g, hidden = head.decoder.predict(None, None, batch_size=1)
        out = []
        for tok, f in zip(tokens, frames):
            lp = head.joint.joint(x[f].view(1, 1, -1), g)[0, 0, 0, tok]
            out.append(float(torch.exp(lp)))
            g, hidden = head.decoder.predict(torch.tensor([[tok]], device=x.device), hidden, batch_size=1)
        return out
