"""rt-transcribe: local video/audio -> speaker-labelled transcript.

  rt-transcribe INPUT [-o OUT_DIR] [--mode headless|model] [--llm qwen3.5-9b] [--speakers N] ...
  rt-transcribe --platform-info

headless (default): raw ASR transcript + edit request (edit_input.tsv, edit_rules.md,
edit_request.json) for a final agent. model: additionally post-edited by a local LLM.
Prints the path of transcript.md on stdout; progress goes to stderr.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .audio import PREPROC, PipelineError
from .config import MIN_TURN
from .pipeline import RunOptions, run
from .platforms import NotSupported, get_platform


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", type=Path, nargs="?", help="video (.mov/.mp4/...) or audio file")
    ap.add_argument("-o", "--out", type=Path, help="output dir (default: <input>_transcript next to input)")
    ap.add_argument("--mode", choices=["headless", "model"], default="headless",
                    help="headless (default): raw transcript + edit request for a final agent; "
                         "model: also post-edit with a local LLM (--llm)")
    ap.add_argument("--llm", help="local model for --mode model (platform default: qwen3.5-9b)")
    ap.add_argument("--lang", help="force one language for everything (uk / ru / en); default: detect per turn")
    ap.add_argument("--langs", default="uk,ru,en", help="languages allowed in per-turn detection")
    ap.add_argument("--model", help="ASR backend (platform default: hybrid); see --platform-info")
    ap.add_argument("--prompt", help="initial prompt for Whisper turns: domain terms, names")
    ap.add_argument("--prompt-file", type=Path, help="read the initial prompt from a file")
    ap.add_argument("--terms", type=Path, metavar="FILE",
                    help="domain terms, one per line ('TkPhone' or 'TkPhone = how it is said, ...'): "
                         "names written as they sound are replaced, and the list goes to the final editor")
    ap.add_argument("--pad", type=float, default=0.15, help="seconds of audio added around each turn")
    ap.add_argument("--no-context", dest="context", action="store_false",
                    help="don't feed the speaker's previous same-language text to Whisper")
    ap.add_argument("--beams", type=int, default=1, help="beam search width (hf whisper backends)")
    ap.add_argument("--overlap", action="store_true", help="transcribe overlapping speech of each speaker")
    ap.add_argument("--preproc", default="norm", choices=list(PREPROC), help="audio clean-up for ASR input")
    ap.add_argument("--min-turn", type=float, default=MIN_TURN, help="drop diarization turns shorter than this (s)")
    ap.add_argument("--speakers", type=int, help="exact number of speakers if known")
    ap.add_argument("--min-speakers", type=int)
    ap.add_argument("--max-speakers", type=int)
    ap.add_argument("--no-diarize", action="store_true", help="label everything as one speaker")
    ap.add_argument("--device", help="diarization device (platform default: mps on mac, cuda on AMD/NVIDIA GPUs, else cpu)")
    ap.add_argument("--no-mp3", action="store_true", help="don't save the extracted mp3")
    ap.add_argument("--keep-wav", action="store_true")
    ap.add_argument("--debug", action="store_true", help="write debug_segments.json")
    ap.add_argument("--platform-info", action="store_true", help="print platform capabilities as JSON and exit")
    return ap


def _term(signum, frame):  # server cancel/timeout: SIGTERM -> run the cleanup in finally
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> None:
    import signal
    signal.signal(signal.SIGTERM, _term)
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        if a.platform_info:
            print(json.dumps(get_platform().describe(full=True), indent=2))
            return
        if not a.input:
            ap.error("input file is required")
        res = run(RunOptions(
            input=a.input, out=a.out, mode=a.mode, llm=a.llm, model=a.model, lang=a.lang, langs=a.langs,
            prompt=a.prompt, prompt_file=a.prompt_file, terms_file=a.terms, pad=a.pad, context=a.context, beams=a.beams,
            overlap=a.overlap, preproc=a.preproc, min_turn=a.min_turn, speakers=a.speakers,
            min_speakers=a.min_speakers, max_speakers=a.max_speakers, no_diarize=a.no_diarize,
            device=a.device, keep_mp3=not a.no_mp3, keep_wav=a.keep_wav, debug=a.debug))
    except (PipelineError, NotSupported) as e:
        sys.exit(f"error: {e}")
    print(res.out_dir / "transcript.md")


if __name__ == "__main__":
    main()
