"""Transformers ASR backends: run on mps (mac), cuda (linux/windows, planned) or cpu."""

from __future__ import annotations

from ..config import MODEL_REVISIONS, SR


def split_long(audio, max_s: float = 28.0, min_s: float = 12.0) -> list:
    """Cut audio longer than max_s at the quietest 100 ms between min_s and max_s."""
    import numpy as np

    out, hop = [], int(0.1 * SR)
    while len(audio) > max_s * SR:
        lo, hi = int(min_s * SR), int(max_s * SR)
        frames = audio[lo:hi][: (hi - lo) // hop * hop].reshape(-1, hop)
        cut = lo + int(np.argmin((frames ** 2).mean(1))) * hop + hop // 2
        out.append(audio[:cut])
        audio = audio[cut:]
    out.append(audio)
    return out


def _auto_device(torch, device: str | None) -> str:
    if device:
        return device
    if torch.backends.mps.is_available():
        return "mps"
    if torch.cuda.is_available():
        return "cuda"
    return "cpu"


class HfWhisper:
    """Transformers Whisper: fine-tuned checkpoints, beam search."""
    has_lid = True

    def __init__(self, repo: str, beams: int = 1, device: str | None = None):
        import torch
        from transformers import WhisperForConditionalGeneration, WhisperProcessor

        self.torch = torch
        self.dev = _auto_device(torch, device)
        self.proc = WhisperProcessor.from_pretrained(repo)
        self.model = WhisperForConditionalGeneration.from_pretrained(
            repo, torch_dtype=torch.float16).to(self.dev).eval()
        self.beams = beams

    def _feats(self, audio):
        f = self.proc(audio, sampling_rate=SR, return_tensors="pt").input_features
        return f.to(self.dev, self.torch.float16)

    def lang_probs(self, audio, allowed):
        torch = self.torch
        with torch.no_grad():
            feats = self._feats(audio[: 30 * SR])
            start = torch.tensor([[self.model.generation_config.decoder_start_token_id]], device=self.dev)
            logits = self.model(input_features=feats, decoder_input_ids=start).logits[0, -1].float()
        ids = {l: self.proc.tokenizer.convert_tokens_to_ids(f"<|{l}|>") for l in allowed}
        p = torch.softmax(torch.stack([logits[i] for i in ids.values()]), 0)
        return dict(zip(ids, p.tolist()))

    def transcribe(self, audio, lang, prompt):
        torch = self.torch
        texts = []
        for piece in split_long(audio):
            kw = {"language": lang, "task": "transcribe", "num_beams": self.beams}
            if prompt:
                kw["prompt_ids"] = torch.tensor(self.proc.get_prompt_ids(prompt[-600:])).to(self.dev)
            with torch.no_grad():
                out = self.model.generate(self._feats(piece), **kw)
            t = self.proc.batch_decode(out, skip_special_tokens=True)[0].strip()
            if prompt and t.startswith(prompt[-600:].strip()):
                t = t[len(prompt[-600:].strip()):].strip()
            texts.append(t)
        return [{"text": " ".join(x for x in texts if x)}]


class HfTdt:
    """Parakeet TDT through transformers (e.g. ihnatov-yuri/parakeet-tdt-0.6b-v3-uk)."""
    has_lid = False

    def __init__(self, repo: str, device: str | None = None):
        import torch
        from transformers import AutoModelForTDT, AutoProcessor

        self.torch = torch
        self.dev = _auto_device(torch, device)
        rev = MODEL_REVISIONS.get(repo)
        self.proc = AutoProcessor.from_pretrained(repo, revision=rev)
        self.model = AutoModelForTDT.from_pretrained(repo, revision=rev).to(self.dev).eval()

    def transcribe(self, audio, lang, prompt):
        texts = []
        for piece in split_long(audio, max_s=60.0, min_s=30.0):
            inp = self.proc(audio=[piece], sampling_rate=SR, return_tensors="pt").to(self.dev)
            with self.torch.no_grad():
                out = self.model.generate(**inp)
            texts.append(self.proc.batch_decode(out.sequences, skip_special_tokens=True)[0].strip())
        return [{"text": " ".join(x for x in texts if x)}]
