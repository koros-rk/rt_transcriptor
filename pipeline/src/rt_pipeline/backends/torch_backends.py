"""Transformers ASR backends (Parakeet TDT, HF Whisper): mps on mac, cuda on Linux GPUs
(AMD ROCm builds use the "cuda" device name too), cpu otherwise."""

from __future__ import annotations

from ..config import MODEL_REVISIONS, SR


FRAME_S = 0.08  # one encoder frame of Parakeet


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
        from ..confidence import pack
        from ..confidence_hooks import enabled

        texts, words, words_ok = [], [], enabled()
        times, offset = [], 0.0  # start of every word (None: this transformers gives no durations)
        for piece in split_long(audio, max_s=60.0, min_s=30.0):
            inp = self.proc(audio=[piece], sampling_rate=SR, return_tensors="pt").to(self.dev)
            steps: list = []
            if words_ok:
                self._record_steps(steps)
            try:
                with self.torch.no_grad():
                    out = self.model.generate(**inp)
            finally:
                self.model.__dict__.pop("_update_model_kwargs_for_generation", None)
            text = self.proc.batch_decode(out.sequences, skip_special_tokens=True)[0].strip()
            texts.append(text)
            if times is not None:
                t = self._times(out, text)
                times = None if t is None else times + [[w, round(offset + s, 2)] for w, s in t]
                offset += len(piece) / SR
            if words_ok:
                w = self._words(out.sequences[0], steps, text)
                words_ok = w is not None
                words += w or []
        seg = {"text": " ".join(x for x in texts if x)}
        if words_ok and words:
            seg["words"] = pack(words, "parakeet")
        if times:
            seg["times"] = times
        return [seg]

    def _times(self, out, text: str) -> list | None:
        """(word, start in seconds) list for one piece from the frames each token took, or None."""
        durations = getattr(out, "durations", None)
        if durations is None:
            return None
        ids, frames = out.sequences[0].tolist(), durations[0].tolist()
        if len(frames) == len(ids) - 1:
            ids = ids[1:]  # sequences start with the decoder start token
        if len(frames) != len(ids):
            return None
        tk, cfg = self.proc.tokenizer, self.model.config
        special = set(getattr(tk, "all_special_ids", []) or []) | {cfg.blank_token_id}
        words, frame = [], 0
        for i, n in zip(ids, frames):
            if i not in special:
                p = tk.convert_ids_to_tokens(i)
                if p.startswith("▁") or not words:
                    words.append([p.lstrip("▁"), (frame + 1) * FRAME_S])
                else:
                    words[-1][0] += p
            frame += n
        words = [w for w in words if w[0].strip()]
        return words if " ".join(w for w, _ in words) == " ".join(text.split()) else None

    def _record_steps(self, steps: list) -> None:
        """Per decoding step: (probability, id) of the most likely token of the joint network's
        token head. Reads the logits only; decoding is unchanged."""
        torch, orig = self.torch, self.model._update_model_kwargs_for_generation
        vocab = self.model.config.vocab_size

        def hook(outputs, *args, **kwargs):
            lg = outputs.logits[:, -1, :vocab].float()
            p, i = torch.softmax(lg, dim=-1).max(dim=-1)
            steps.append((p[0], i[0]))
            return orig(outputs, *args, **kwargs)

        self.model._update_model_kwargs_for_generation = hook  # instance attribute, removed after generate

    def _words(self, seq, steps, text):
        """(word, p) list for one piece, or None when the recorded steps do not line up with the
        output (then this call reports no confidence)."""
        from ..confidence import sentencepiece_words
        from ..confidence_hooks import warn_once

        try:
            ids = seq[1:].tolist()  # sequences start with the decoder start token
            if len(steps) < len(ids):
                raise ValueError(f"{len(steps)} steps for {len(ids)} tokens")
            if [int(i) for _, i in steps[: len(ids)]] != ids:
                raise ValueError("recorded tokens differ from the decoded sequence")
            tk = self.proc.tokenizer
            special = set(getattr(tk, "all_special_ids", []) or []) | {self.model.config.blank_token_id}
            keep = [(t, float(p)) for t, (p, _) in zip(ids, steps) if t not in special]
            words = sentencepiece_words(tk.convert_ids_to_tokens([t for t, _ in keep]), [p for _, p in keep])
            if " ".join(w for w, _ in words) != " ".join(text.split()):
                raise ValueError("words do not reproduce the text")
            return words
        except Exception as e:  # noqa: BLE001
            warn_once(e)
            return None
