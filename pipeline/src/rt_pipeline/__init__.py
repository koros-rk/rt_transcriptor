"""rt-pipeline: local speaker-separated transcription (Ukrainian / Russian / English).

Layers inside the package:
  config / util      constants, logging, HF token, pinned model revisions
  audio              ffmpeg extraction + ASR pre-processing
  diarize            pyannote diarization (child process, cached)
  lid / filters      per-turn language choice, hallucination filter
  asr                per-turn transcription driver (backend-agnostic)
  turns / outputs    turn merging, utterances, md/txt/srt/json, edit request
  edits              apply post-edits (agent or local model) to a transcript
  local_edit         "model" finishing mode: local LLM post-edit with guard
  platforms          platform profiles: mac and linux (implemented), windows (experimental)
  pipeline / cli     orchestration (importable `run()`) and the `rt-transcribe` CLI
"""

__version__ = "0.1.0"
