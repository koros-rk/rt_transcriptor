"""ffmpeg: audio extraction and ASR pre-processing (cross-platform)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .config import SR
from .util import log


class PipelineError(RuntimeError):
    """User-facing failure (bad input, missing token, ...)."""


def extract_audio(src: Path, out_dir: Path, keep_mp3: bool) -> Path:
    """One ffmpeg pass (a 10 GB .mov is read once, not twice) -> 16 kHz wav (+ mp3)."""
    wav = out_dir / "audio.wav"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
           "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(wav)]
    mp3 = out_dir / f"{src.stem}.mp3"
    if keep_mp3 and mp3.resolve() == src.resolve():
        log(f"ffmpeg: {mp3.name} is the input itself, not re-encoding it")
        keep_mp3 = False
    if keep_mp3:
        cmd += ["-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(mp3)]
    log(f"ffmpeg: {src.name} -> 16 kHz mono wav" + (f" + {mp3.name}" if keep_mp3 else ""))
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        err = r.stderr.strip().splitlines()[-3:]
        if "0:a:0" in r.stderr or "does not contain any stream" in r.stderr:
            raise PipelineError(f"No audio track in {src.name}")
        raise PipelineError(f"ffmpeg could not read {src.name}: " + " | ".join(err))
    return wav


# Audio clean-up applied to the ASR input only (diarization always sees the original).
PREPROC = {
    "none": None,
    # even out quiet/loud speakers and remove rumble (default). m=100: the filter's default gain
    # limit (x10) leaves very quiet recordings (-60 dB mean) at about -40 dB
    "norm": "highpass=f=70,dynaudnorm=f=150:g=15:p=0.9:m=100",
    # speech-specific normaliser (fast attack/release per syllable)
    "speech": "highpass=f=70,speechnorm=e=6.25:r=0.00001:l=1",
    # FFT noise reduction + levelling
    "denoise": "highpass=f=70,afftdn=nf=-25:tn=1,dynaudnorm=f=150:g=15:p=0.9",
    # non-local-means noise reduction (slower, gentler on voice) + levelling
    "nlm": "highpass=f=70,anlmdn=s=0.0003:p=0.002:r=0.006,dynaudnorm=f=150:g=15:p=0.9",
}


def preprocess(wav: Path, name: str) -> Path:
    flt = PREPROC[name]
    if not flt:
        return wav
    out = wav.with_name(f"audio_{name}.wav")
    log(f"ffmpeg: preprocessing for ASR ({name})")
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(wav), "-af", flt,
                    "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(out)], check=True)
    return out
