"""openai-whisper (PyTorch) backend: Whisper large-v3-turbo on cuda (NVIDIA / AMD ROCm) or cpu.

The PyTorch original that mlx-whisper ports: same language-ID, temperature fallback and segment
fields (`no_speech_prob`, `avg_logprob`), so the shared turn logic and hallucination filter keep
their thresholds (mac parity probe 2026-12-06: 48/48 language decisions, <= 1 % word diff).
"""

from __future__ import annotations

import gc

import numpy as np

from ..config import WHISPER_CHECKPOINTS, WHISPER_DIR
from ..confidence_hooks import add_words_safely


def _renorm(p: dict[str, float]) -> dict[str, float]:
    tot = sum(p.values()) or 1.0
    return {k: v / tot for k, v in p.items()}


def empty_cache() -> None:
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001
        pass


class TorchWhisper:
    has_lid = True

    def __init__(self, name: str = "turbo", device: str = "cuda"):
        self.name, self.dev = name, device
        self.fp16 = device != "cpu"
        self.model = None

    def _load(self):
        if self.model is not None:
            return self.model
        import whisper

        want = WHISPER_CHECKPOINTS.get(self.name)
        url = whisper._MODELS.get(self.name, "")
        if not want or url.split("/")[-2:-1] != [want]:
            raise RuntimeError(f"openai-whisper checkpoint {self.name!r} is not the pinned one "
                               f"(pinned {want}, package has {url or 'none'})")
        dev = "cpu" if self.dev == "mps" else self.dev
        # map_location=dev: the checkpoint tensors go straight to the GPU, the fp32 module built on
        # the host is moved and released inside load_model (transient host peak ~3 GB)
        m = whisper.load_model(self.name, device=dev, download_root=str(WHISPER_DIR))
        if self.dev == "mps":  # alignment_heads is a sparse buffer MPS cannot hold
            m.alignment_heads = m.alignment_heads.to_dense()
            m = m.to("mps")
        if self.fp16:
            # fp16 weights, but whisper's LayerNorm runs in fp32 (it upcasts its input), so those
            # stay fp32: the same numbers as openai-whisper's own fp16 path (fp32 weights cast to
            # fp16 per op) at half the VRAM
            import torch
            m = m.half()
            for mod in m.modules():
                if isinstance(mod, torch.nn.LayerNorm):
                    mod.float()
        self.model = m.eval()
        return self.model

    def lang_probs(self, audio, allowed):
        import torch
        from whisper.audio import N_FRAMES, log_mel_spectrogram, pad_or_trim

        m = self._load()
        mel = log_mel_spectrogram(torch.from_numpy(audio), n_mels=m.dims.n_mels)
        mel = pad_or_trim(mel, N_FRAMES).to(self.dev, torch.float16 if self.fp16 else torch.float32)
        with torch.no_grad():
            _, probs = m.detect_language(mel)
        return _renorm({l: float(probs.get(l, 0.0)) for l in allowed})

    def transcribe(self, audio, lang, prompt):
        import whisper

        res = whisper.transcribe(self._load(), audio, language=lang, initial_prompt=prompt,
                                 condition_on_previous_text=False, verbose=None, fp16=self.fp16)
        add_words_safely(self._add_words, res["segments"], audio, res.get("language") or lang)
        return res["segments"]

    def _add_words(self, segments, audio, lang):
        """Per-word confidence (confidence.py): one teacher-forced pass per 30-s window."""
        import torch
        from whisper.audio import N_FRAMES, N_SAMPLES, log_mel_spectrogram, pad_or_trim
        from whisper.timing import WordTiming, merge_punctuations
        from whisper.tokenizer import get_tokenizer

        from ..confidence import pack, whisper_segment_words

        m = self._load()
        tok = get_tokenizer(m.is_multilingual, num_languages=m.num_languages, language=lang, task="transcribe")
        mel = log_mel_spectrogram(torch.from_numpy(np.ascontiguousarray(audio)), m.dims.n_mels, padding=N_SAMPLES)
        content = mel.shape[-1] - N_FRAMES
        dtype = torch.float16 if self.fp16 else torch.float32

        def window_probs(seek, text_tokens):
            win = pad_or_trim(mel[:, seek: seek + min(N_FRAMES, content - seek)], N_FRAMES).to(self.dev, dtype)
            toks = torch.tensor([[*tok.sot_sequence, tok.no_timestamps, *text_tokens, tok.eot]], device=self.dev)
            with torch.no_grad():
                logits = m.logits(toks, m.embed_audio(win[None]))[0]
            p = torch.softmax(logits[len(tok.sot_sequence): -2, : tok.eot].float(), dim=-1)
            idx = torch.tensor(text_tokens, device=self.dev)[:, None]
            return p.gather(1, idx).squeeze(1).cpu().numpy()

        for seg, words in zip(segments, whisper_segment_words(segments, window_probs, tok, WordTiming,
                                                             merge_punctuations)):
            seg["words"] = pack(words, "whisper")

    def free(self) -> None:
        self.model = None
        empty_cache()
