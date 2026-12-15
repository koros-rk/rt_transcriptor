"""Pipeline orchestration: importable `run()` used by the CLI (and by services).

Stages (written to <out>/pipeline_status.json while running):
  extract -> preprocess -> diarize -> asr -> outputs -> [local_edit] -> done   (the edit request
  is written between local_edit and done, without a stage of its own)
At the end <out>/result.json describes what was produced.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import __version__
from .asr import transcribe_turns
from .audio import PREPROC, PipelineError, extract_audio, preprocess
from .config import MIN_TURN, SR, TOKEN_VAR, WHISPER_LANGS
from .diarize import diarize
from .outputs import write_edit_request, write_outputs, write_word_confidence
from .platforms import get_platform
from .terms import apply_terms, read_terms
from .turns import fixed_windows, group_utterances, merge_turns, pause_windows, rename_speakers
from .util import get_token, log


@dataclass
class RunOptions:
    input: Path
    out: Path | None = None
    mode: str = "headless"            # headless | model
    llm: str | None = None            # model mode: local LLM alias or repo (platform default)
    model: str | None = None          # ASR backend (platform default: hybrid)
    lang: str | None = None
    langs: str = "uk,ru,en"
    prompt: str | None = None
    prompt_file: Path | None = None
    terms_file: Path | None = None    # domain terms (terms.py), one per line
    pad: float = 0.15
    context: bool = True
    beams: int = 1
    overlap: bool = False
    preproc: str = "norm"
    min_turn: float = MIN_TURN
    speakers: int | None = None
    min_speakers: int | None = None
    max_speakers: int | None = None
    no_diarize: bool = False
    device: str | None = None         # diarization device (platform default)
    keep_mp3: bool = True
    keep_wav: bool = False
    debug: bool = False


@dataclass
class RunResult:
    out_dir: Path
    mode: str
    edited_by: str | None
    seconds: float
    files: list[str] = field(default_factory=list)


def _status(out_dir: Path, stage: str, state: dict | None = None, **extra) -> None:
    if state is not None:
        state["stage"] = stage
    tmp = out_dir / "pipeline_status.json.tmp"  # atomic: the server may read it at any moment
    tmp.write_text(json.dumps({"stage": stage, "time": time.time(), **extra}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(out_dir / "pipeline_status.json")


def run_local_edit(out_dir: Path, llm: str) -> bool:
    """Model-head mode: local LLM post-edit in a child process (ASR memory released first).
    On failure the raw transcript stays as the result."""
    get_platform().free_asr_memory()
    log(f"local post-edit: {llm}")
    t0 = time.time()
    try:
        subprocess.run([sys.executable, "-m", "rt_pipeline.local_edit", str(out_dir), "--model", llm], check=True)
        log(f"local post-edit done in {time.time() - t0:.0f}s (raw ASR kept in transcript_raw.json)")
        return True
    except (subprocess.CalledProcessError, OSError) as e:
        log(f"local post-edit FAILED ({getattr(e, 'returncode', None) or e}); keeping the raw transcript")
        return False


def run(o: RunOptions) -> RunResult:
    """Run the pipeline. On any failure pipeline_status.json says {"stage": "failed", "error": ...,
    "failed_stage": ...} and no result.json is left from an earlier run in the same folder."""
    state = {"out_dir": None, "stage": "setup"}
    try:
        return _run(o, state)
    except BaseException as e:  # incl. KeyboardInterrupt / SIGTERM (SystemExit), see cli.py
        if state["out_dir"] is not None:
            err = e if isinstance(e, PipelineError) else f"{type(e).__name__}: {e}"
            try:
                _status(state["out_dir"], "failed", failed_stage=state["stage"], error=str(err)[:500])
            except OSError:
                pass
        if isinstance(e, subprocess.CalledProcessError):
            raise PipelineError(f"{state['stage']} worker failed (exit {e.returncode}); see the log above") from e
        if isinstance(e, (FileNotFoundError, IsADirectoryError)) and state["stage"] == "setup":
            raise PipelineError(f"cannot read {e.filename}") from e
        raise


def _run(o: RunOptions, state: dict) -> RunResult:
    plat = get_platform()
    if o.mode not in ("headless", "model"):
        raise PipelineError(f"unknown mode {o.mode!r} (headless | model)")
    model = o.model or plat.default_asr
    llm = o.llm or plat.default_llm
    device = o.device or plat.diar_device
    # --model / --llm also accept any HF repo: in a service these come from API callers, and an
    # unknown repo means downloading (and running) unvalidated multi-GB weights on the fly.
    if os.environ.get("RT_ALLOW_UNPINNED") != "1":
        for what, name, known in (("--model", model, [*plat.asr_backends(), "hybrid:"]),
                                  ("--llm", llm, [*plat.llm_aliases, *plat.llm_aliases.values()])):
            if o.mode != "model" and what == "--llm":
                continue
            if not (name in known or name.startswith("hybrid:") or Path(name).expanduser().is_dir()):
                raise PipelineError(f"{what} {name!r} is not a known/pinned model ({', '.join(k for k in known if k != 'hybrid:')}); "
                                    "set RT_ALLOW_UNPINNED=1 to allow arbitrary Hugging Face repos")
    if o.preproc not in PREPROC:
        raise PipelineError(f"unknown preproc {o.preproc!r}: {', '.join(PREPROC)}")

    src = Path(o.input).expanduser().resolve()
    if not src.exists():
        raise PipelineError(f"Not found: {src}")
    out_dir = Path(o.out or src.with_name(f"{src.stem}_transcript")).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    state["out_dir"] = out_dir
    # a result.json (or word confidence) from an earlier run (e.g. before a hint rerun) must not
    # describe this one
    for stale in ("result.json", "word_confidence.json", "edit_terms.txt", "terms_applied.json", "edit_unclear.tsv",
                  # a headless rerun of a model-mode job must not leave its local-edit files behind
                  "edits_local.json", "edits_local_pairs.json", "local_edit_log.json"):
        (out_dir / stale).unlink(missing_ok=True)
    t_all = time.time()
    prompt = o.prompt
    if o.prompt_file:
        prompt = Path(o.prompt_file).read_text(encoding="utf-8").strip()
    terms = read_terms(o.terms_file) if o.terms_file else {}
    allowed = [l.strip() for l in o.langs.split(",") if l.strip()]
    bad = [l for l in [*allowed, *([o.lang] if o.lang else [])] if l not in WHISPER_LANGS]
    if not allowed or bad:
        raise PipelineError(f"bad --langs/--lang {bad or o.langs!r}: use Whisper codes, e.g. uk,ru,en")

    _status(out_dir, "extract", state)
    wav = extract_audio(src, out_dir, keep_mp3=o.keep_mp3)
    temps = [wav, wav.with_suffix(".diar.json")]  # deleted on success AND on failure
    try:
        import soundfile as sf
        if PREPROC[o.preproc]:
            temps.append(wav.with_name(f"audio_{o.preproc}.wav"))  # see preprocess()
        _status(out_dir, "preprocess", state)
        asr_wav = preprocess(wav, o.preproc)
        duration = sf.info(str(asr_wav)).frames / SR
        if duration < 0.1:  # pyannote crashes on an empty waveform (on mps, then again on cpu)
            raise PipelineError(f"{src.name}: the audio track is empty ({duration:.1f} s)")

        # 1) who speaks when (child process, cached). Turn boundaries are used even with
        # --no-diarize: they cut audio at pauses, so language-ID runs per phrase.
        _status(out_dir, "diarize", state, duration_sec=round(duration, 1))
        if o.no_diarize and not get_token():
            log(f"--no-diarize without {TOKEN_VAR}: cutting at pauses (ffmpeg silencedetect)")
            turns = pause_windows(wav, duration)
        else:
            try:
                turns = diarize(wav, device, o.speakers, o.min_speakers, o.max_speakers, o.overlap)
            except subprocess.CalledProcessError:
                if not plat.diar_fallback or device == plat.diar_fallback:
                    raise
                log(f"{device} diarization failed; retrying on {plat.diar_fallback}")
                turns = diarize(wav, plat.diar_fallback, o.speakers, o.min_speakers, o.max_speakers, o.overlap)
        if o.no_diarize:
            turns = [(s, e, "SPEAKER_00") for s, e, _ in turns]
        turns = merge_turns(turns, min_turn=o.min_turn)
        if not turns:
            log("diarization found no speech; transcribing whole file")
            turns = fixed_windows(duration)

        # 2) what was said, language detected per turn. Audio is loaded only now, so the
        # parent does not hold it while pyannote runs.
        _status(out_dir, "asr", state, turns=len(turns))
        audio, _ = sf.read(str(asr_wav), dtype="float32")
        debug: list | None = [] if o.debug else None
        chunks = transcribe_turns(audio, turns, model, o.lang, allowed, prompt, debug,
                                  pad_s=o.pad, context=o.context, beams=o.beams)
        if debug is not None:
            (out_dir / "debug_segments.json").write_text(json.dumps(debug, ensure_ascii=False, indent=1),
                                                         encoding="utf-8")
        utts = group_utterances(chunks)
        rename_speakers(utts)
        if terms:  # names written as they sound -> the caller's spelling
            applied = apply_terms(utts, terms)
            log(f"terms: {len(terms)} given, {len(applied)} replacements")
            (out_dir / "terms_applied.json").write_text(json.dumps(applied, ensure_ascii=False, indent=1),
                                                        encoding="utf-8")
        # per-word confidence goes to its own file, never into the transcript
        write_word_confidence(out_dir, utts)
        langs = sorted({l for u in utts for l in u["lang"].split("+")})
        meta = {"asr_model": model, "lang": o.lang or "auto (" + ", ".join(langs) + ")",
                "speakers": len({u["speaker"] for u in utts}),
                "duration_sec": round(duration, 1)}
        if o.no_diarize:  # only then: a diarized transcript.json stays exactly as before
            meta["diarized"] = False
        _status(out_dir, "outputs", state)
        write_outputs(utts, out_dir, src, meta)
    finally:
        # only the files this run created (never a glob over the user's folder)
        for f in temps:
            if not (o.keep_wav and f.suffix == ".wav"):
                f.unlink(missing_ok=True)

    # 3) finishing: "model" mode post-edits with a local LLM; both modes leave an edit request
    audio = chunks = None  # noqa: F841  (release audio before the LLM loads)
    if o.mode == "model":
        _status(out_dir, "local_edit", state, llm=llm)
    edited = o.mode == "model" and run_local_edit(out_dir, llm)
    # a failed local edit must not be reported to the final agent as "already post-edited"
    write_edit_request(out_dir, edited_by=llm if edited else None, terms=terms)

    secs = time.time() - t_all
    files = sorted(p.name for p in out_dir.iterdir() if p.is_file() and p.name != "pipeline_status.json")
    res = RunResult(out_dir=out_dir, mode=o.mode, edited_by=llm if edited else None, seconds=round(secs, 1),
                    files=files)
    manifest = {**asdict(res), "out_dir": str(out_dir), "source": str(src), "pipeline_version": __version__,
                "platform": plat.name, "asr_model": model, "local_edit_failed": o.mode == "model" and not edited,
                "environment": plat.describe(full=True)}
    (out_dir / "result.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    _status(out_dir, "done", seconds=res.seconds)
    log(f"done in {secs:.0f}s -> {out_dir}")
    return res
