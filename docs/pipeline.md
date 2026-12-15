# Pipeline backend (`pipeline/src/rt_pipeline`)

Entry points: the `rt-transcribe` CLI (`cli.py`) and the importable
`rt_pipeline.pipeline.run(RunOptions(...)) -> RunResult`. All numbers below come from
`config.py` unless stated otherwise.

## Stages

`run()` writes the current stage to `<out>/pipeline_status.json` (atomically, via a `.tmp` file
and rename) so the server can show progress.

| # | Stage (`pipeline_status.json`) | What happens | Extra status fields |
|---|---|---|---|
| 0 | *(setup, not written)* | validate mode, platform, models, preproc, input path, languages; create the output folder; delete an old `result.json`, `word_confidence.json`, `edits_local.json`, `edits_local_pairs.json`, `local_edit_log.json` | – |
| 1 | `extract` | one ffmpeg pass: `audio.wav` (16 kHz mono PCM) and, unless `--no-mp3`, `<input stem>.mp3` (libmp3lame `-q:a 2`) | – |
| 2 | `preprocess` | ASR-only filter (default `norm`) → `audio_<preproc>.wav`; diarization always sees the original wav | – |
| 3 | `diarize` | pyannote in a child process (cached), or pause windows; turn merging | `duration_sec` |
| 4 | `asr` | per-turn language-ID, routing, transcription, hallucination filter; utterances; speaker renaming; `word_confidence.json` | `turns` |
| 5 | `outputs` | `transcript.md/.txt/.srt/.json` (and `debug_segments.json` with `--debug`, written at the end of stage 4) | – |
| 6 | `local_edit` (model mode only) | local LLM post-edit in a child process | `llm` |
| 7 | *(edit request, no status)* | `edit_request.json`, `edit_input.tsv`, `edit_rules.md`, `edit_confidence.tsv` | – |
| 8 | `done` | `result.json` written, then status `done` | `seconds` |
| – | `failed` | any exception after the output folder exists | `failed_stage`, `error` (≤ 500 chars) |

The temporary files `audio.wav`, `audio.diar.json` and `audio_<preproc>.wav` are deleted on
success and on failure (only those exact files; `--keep-wav` keeps the wav files). On SIGTERM the
CLI raises `SystemExit(143)`, so the same cleanup and the `failed` status run.

Validation before any work (stage 0), each a `PipelineError` / `NotSupported` (exit 1):
- `--mode` must be `headless` or `model`.
- The platform must be supported (Apple Silicon macOS or Linux); anything else is refused by
  `get_platform()` with `NotSupported` before any work.
- Unless `RT_ALLOW_UNPINNED=1`: `--model` must be one of the platform's `asr_backends()`, start
  with `hybrid:`, or be an existing local folder; in model mode `--llm` must be a known alias or
  its repo (or a local folder).
- `--preproc` must be a key of `PREPROC`; the input must exist; every code in `--langs` / `--lang`
  must be a Whisper language code (`WHISPER_LANGS`) — an unknown code (`ua`) would otherwise never be
  chosen or would fail only after diarization.

## Step by step

### 1–2. Audio

`audio.extract_audio` maps the first audio stream (`-map 0:a:0`); "No audio track in X" if there
is none, otherwise "ffmpeg could not read X: <last stderr lines>". If the input is itself
`<stem>.mp3` in the output folder, it is not re-encoded. An empty track (< 0.1 s) fails with
"the audio track is empty" (pyannote would crash).

Pre-processing filters (`audio.PREPROC`, ASR input only):

| Name | ffmpeg filter |
|---|---|
| `none` | – |
| `norm` (default) | `highpass=f=70,dynaudnorm=f=150:g=15:p=0.9:m=100` (gain limit ×100: with ffmpeg's default ×10 very quiet recordings stay quiet) |
| `speech` | `highpass=f=70,speechnorm=e=6.25:r=0.00001:l=1` |
| `denoise` | `highpass=f=70,afftdn=nf=-25:tn=1,dynaudnorm=f=150:g=15:p=0.9` |
| `nlm` | `highpass=f=70,anlmdn=s=0.0003:p=0.002:r=0.006,dynaudnorm=f=150:g=15:p=0.9` |

### 3. Diarization and turns

`diarize.diarize()` runs `python -m rt_pipeline.workers diarize WAV OUT_JSON --device D
[--speakers N] [--min-speakers N] [--max-speakers N]` with the token in the child's `HF_TOKEN`.
The worker loads `pyannote/speaker-diarization-community-1` at its pinned revision, runs it on
the in-memory waveform, and writes `{"exclusive": [[start, end, speaker], ...], "regular": [...]}`
(seconds, sorted). `exclusive` has one speaker at a time (default); `regular` keeps overlapping
speech and is used with `--overlap`.

If diarization fails on the platform device (`mps` / `cuda`), it is retried once on the fallback
device (`cpu`).

**Cache.** Results are cached in `$RT_CACHE_DIR/diar/<key>.json` (default
`~/.cache/rt-transcriptor/diar/`):

```
key = sha1(audio.wav bytes)[:16] + "-{speakers}-{min_speakers}-{max_speakers}-" + tag
tag = sha1("pyannote/speaker-diarization-community-1@<revision>|<pyannote.audio version>")[:6]
```

- The hash is over the extracted 16 kHz wav (before pre-processing), so a rerun with another
  `preproc`, hint or ASR option reuses the cache; speaker-count options do not.
- The token is needed only on a cache miss.
- Entries are written atomically (temp file + rename) and schema-checked on read (an unreadable
  entry is recomputed). The cache is never pruned automatically and holds only timings and
  pyannote speaker labels.

**Without a token and with `--no-diarize`**, `turns.pause_windows` cuts the audio at pauses
(ffmpeg `silencedetect=noise=-35dB:d=0.3`), splits stretches longer than 30 s, and drops pieces
shorter than `MIN_TURN`. With a token, `--no-diarize` still runs diarization (its turn
boundaries cut the audio at pauses, so language-ID works per phrase) and then labels every turn
`SPEAKER_00`.

**Turn merging** (`turns.merge_turns`): turns shorter than `MIN_TURN` = 0.5 s are dropped
(crosstalk, "угу"); consecutive turns of one speaker are joined when the gap is ≤ 1.0 s and the
joined chunk is ≤ 30 s. If nothing remains, the file is cut into fixed 30-s windows.

### 4. Per-turn ASR (`asr.transcribe_turns`)

Whisper normally detects one language from the first 30 s of a file; in mixed uk/ru/en
conversations that makes it transcribe or translate everything into that language. The
pipeline therefore transcribes **each turn separately** and picks its language per turn.

Each turn becomes a chunk of audio from `start − pad` to `end + pad` (`--pad`, default 0.15 s).

**Pass 1 — language-ID** (only if no `--lang` and the backend has language-ID): the encoder's
language probabilities over the allowed languages (`--langs`, default `uk,ru,en`), renormalised to
sum to 1.

**Speaker priors** (`lid.speaker_priors`): for every speaker, the duration-weighted language
distribution over that speaker's chunks of at least `SHORT_CHUNK` = 4.0 s, smoothed as
`0.9 · p + 0.1 / len(allowed)` so a rare language can still win. Priors are logged.

**Language choice** (`lid.pick_lang`), with `best` = the most probable language of the chunk,
`dom` = the speaker's dominant prior language, `short` = chunk < 4.0 s:

1. The speaker has no prior (no chunk ≥ 4 s) → `best`.
2. Required confidence `need`:
   - `SWITCH_LID` = 0.98 if the chunk is short, `best ≠ dom` and `prior[dom] ≥ DOMINANT_PRIOR` = 0.6
     (switching a short turn away from a clear main language needs strong evidence: "Добре"
     → ru 0.95 happens);
   - otherwise `CONFIDENT_LID` = 0.9.
3. `probs[best] ≥ need` → `best`.
4. `need` was `SWITCH_LID` → `dom` (stay in the speaker's language).
5. Otherwise → argmax of `probs[l] · prior[l]^k`, with k = 2 for short chunks and 1 for long ones
   (Whisper language-ID leans to Russian on Ukrainian speech).

**Surzhyk check** (`lid.maybe_surzhyk`, `words.mostly_ukrainian`). Whisper's language-ID gives Russian
≥ 0.9 for mixed Ukrainian–Russian speech, so no threshold helps. A turn taken for Russian is checked
by its words when the speaker's Ukrainian prior is at least `SURZHYK_PRIOR` = 0.3: Parakeet UK
transcribes it as well, and if the draft has at least `UK_MARGIN` = 2 times more Ukrainian than
Russian words, the turn becomes `uk` and keeps the draft; otherwise Whisper transcribes it as
Russian. Only words that exist in one of the two languages count; common words and Latin words
(English terms) do not vote. Speakers below the prior are not checked: Parakeet UK writes Russian
speech with Ukrainian words, which would move real Russian. The check needs the `hybrid` backend
and no `--lang`. The two thresholds were chosen on two live recordings (2026-12-14).

With `--lang X` every turn gets X. A backend without language-ID and no `--lang` labels the turn
afterwards from its alphabet (`lid.script_lang`: Latin majority → en; і/ї/є/ґ/' vs ы/э/ъ/ё → uk/ru).

**Routing (`hybrid`, the default).** `Hybrid.prefetch` sends every turn whose language is in
`alt_langs` = {uk, en} to Parakeet TDT 0.6B v3 UK in one batch and, on Linux, every Russian turn to
GigaAM-v4; what remains is transcribed by Whisper large-v3-turbo. On a Mac Whisper's memory is released while
the Parakeet child runs and Whisper reloads lazily for the Russian turns. If the alternative
backend fails for any reason (including out-of-memory), the error is logged and those turns
fall back to Whisper. `hybrid:<whisper>:<alt>[:<russian>]` selects other backends:
`hybrid:turbo:parakeet-uk` = Russian in Whisper again (the default on a Mac, where GigaAM has not been
tried; there `hybrid:turbo:parakeet-uk:gigaam` turns it on).

**Russian: GigaAM-v4** (`backends/gigaam.py`, `ai-sage/GigaAM-v4`, MIT, 238M, Russian and English).
Measured 2026-12-14 against Whisper turbo on the Russian turns of 31 test files: whole-file WER 14.2 vs
13.9 % (Russian files 15.7 vs 16.2, Russian with many English names 15.4 vs 14.3), 12 times faster
(55 min of turns: 40 vs 468 s on an RX 7800 XT), 0.65 vs 2.1 GB, no loops and the same text on every run. It
often writes English terms in Cyrillic: `--terms` and the final editor repair them. No word confidence, so
Russian lines have no entries in `edit_confidence.tsv`. A prompt (hint) does not reach it.
- The model comes with its own Python code. The file is pinned by SHA-256 (`GIGAAM_CODE_SHA256`); another
  file is refused. Changing the pin means reading the new file first.
- It runs in a child process **without network** (`netlock.py`): a seccomp filter on Linux, `sandbox-exec`
  on a Mac. The child checks that the network is gone before it imports the model code; if not, it stops
  and the turns go to Whisper.
- Input is cut to ≤ 28 s at the quietest place: over 30 s the model writes garbage.

**Short turns with their surroundings** (`wide.py`). A turn of a second or two gives the model nothing
to go by, and it writes fluent nonsense. After the first Parakeet pass (and the surzhyk check, so the
languages are final) every uk/en turn, and every Russian one in GigaAM, shorter than `WIDE_TURN` = 5 s is recognised once more together with
up to `WIDE_SIDE` = 6 s of the neighbouring turns on both sides, and only the words that fall into the
turn itself are kept, by the word times of the model. Other turns do not change.
- Only neighbours of the **same language** are used, not across a silence over `WIDE_GAP` = 3 s: in a window
  with several languages the model stays in one and garbles the rest (two trilingual files: 10 → 18 % WER).
- The first text stays when the second has no words, or when the turn has ≥ 5 words and the second pass
  gives under half of them.
- Measured 2026-12-14 on five test files: WER 14.1 → 13.6 %, surzhyk 39.5 → 38.0 %; 12 s per side gives
  the same. A live call with many short replies: +36 s of GPU for 38 min of audio.
- Known flaw: a word of the neighbour at the edge now and then.

**Pass 2 — transcription.** For each turn in order:
- **Prompt.** `--prompt` / `--prompt-file` is Whisper's initial prompt. With context on (default;
  `--no-context` turns it off) the speaker's previous text *in the same language* is appended,
  last 300 characters (the history per speaker+language keeps 1000 characters). Parakeet ignores
  prompts, so a hint affects only Whisper turns (Russian on a Mac or with `hybrid:turbo:parakeet-uk`,
  and fallbacks). GigaAM takes none either; `--terms` is the way to give names to every backend.
- **What enters the context.** Only segments with `avg_logprob ≥ CONTEXT_LOGPROB` = −0.8; not a
  loop, and not a text the context already ends with. The transcript itself keeps unsure text.
- **Loops** (`filters.is_loop`: ≥ 10 words of which under 25 % are different, "Погода. Погода. …").
  A looped turn is transcribed once more without the context; a segment that still loops is dropped.
- Whisper runs with `condition_on_previous_text=False`.
- **Hallucination filter** (`filters.is_hallucination`), per segment, on the text normalised to
  lower-case letters/digits/spaces/hyphens. A segment is dropped when:
  1. its normalised text is empty;
  2. it contains a phrase of `HALLU_ALWAYS` ("продолжение следует", "субтитры", "редактор
     субтитров", "спасибо за просмотр", "дякую за перегляд", "дякуємо за перегляд", "субтитри",
     "thanks for watching", "thank you for watching", "please subscribe", "амара.орг",
     "amara.org") and is shorter than 60 characters;
  3. `no_speech_prob > 0.6` and `avg_logprob < −1.0`;
  4. the chunk is shorter than `HALLU_MAX_DUR` = 3.0 s and the whole text is one of `HALLU_SHORT`
     ("thank you", "thanks", "you", "so", "bye", "okay", "ok", "mm-hmm", "hmm", "uh", "um",
     "спасибо", "дякую", "начнем", "все", "угу", …);
  5. the chunk is shorter than 3.0 s and `avg_logprob < LOW_LOGPROB` = −1.5;
  6. it repeats the previous kept segment of the same turn.
  (Parakeet returns no `no_speech_prob` / `avg_logprob`, so only rules 1, 2, 4 and 6 apply to it.)
- The kept segments form the turn's text; a turn with no text is dropped.

**Utterances.** `turns.group_utterances` joins consecutive turns of the same speaker with a gap
≤ 1.5 s into one utterance; its `lang` becomes e.g. `uk+en`. `turns.rename_speakers` maps pyannote
labels to `Спікер 1`, `Спікер 2`, … in order of first appearance.

#### Unclear places (`edit_unclear.tsv`)

`unclear.py`, for the final editor: a run of words of one line where at least `UNCLEAR_MIN_LOW` = 2 of
`UNCLEAR_WINDOW` = 6 neighbouring words are below `UNCLEAR_P` of their model (Parakeet and Whisper 0.8,
GigaAM 0.7; GigaAM's confidence is the probability greedy decoding gave each token). The text is never cut
here: the editor restores the words or replaces exactly that fragment with `[нерозбірливо]`, and the server's
guard lets `[нерозбірливо]` replace only a listed place. Measured 2026-12-15 on the test set: about 4 % of
the words of Parakeet lines and 6 % of GigaAM lines are listed; 35 % and 25 % of the listed words are wrong
(against 8 % and 12 % of all words), and the places hold about a fifth of the words of garbled phrases.
Confidence of GigaAM separates right from wrong words poorly (AUC 0.65, Parakeet 0.79).

The editor handles them in its one pass (Haiku 5.5, 15 recordings): WER 15.33 → 14.85 (14.89 without the
places), words in garbled phrases 1490 → 1398 (1435), 15 marks, and 88 % of the words under them were
wrong. A second pass for the places only marked six times as much, but only 45 % of the words under its
marks were wrong, and WER went up: rejected.
Qwen3.5 9B with the same request (llama.cpp, 15 recordings) placed no mark at all, and its edits raised
WER 15.33 → 15.60: for the local mode the places need their own handling in `local_edit.py` (not done).

#### Domain terms (`--terms`)

`terms.apply_terms` runs on the finished utterances, before any file is written. Each term gets a
phonetic key: a Latin term is first spelled out in Cyrillic (`say`: CamelCase parts, abbreviations by
letters), then similar sounds are merged (и/і/ы, о/а, voiced/unvoiced, double letters). A window of 1-3
words becomes the term when its key, with or without the case ending, is at least `TERM_SIMILARITY` = 0.8
similar (keys up to `TERM_EXACT_LEN` = 5 must be equal) **and** one of its words is not an ordinary
uk / ru / en word by `wordfreq`. This second condition is what keeps "tower" from becoming "Docker".
A window never crosses punctuation. Measured 2026-12-14 with a real list of 792 terms: 28 replacements
in ten live recordings, all plausible; in 147k words of reference texts 8, all of the kind
"Телеграме" → "Telegram". Beam search with a term bonus inside Parakeet was tried instead: it inserted
terms nobody said and cost 0.3-0.8 points of WER on ordinary speech.

**Known problem: surzhyk and Ukrainian taken for Russian.** Whisper's language-ID gives Russian
0.86–0.99 for mixed Ukrainian–Russian speech and for some plain Ukrainian turns (live recordings,
2026-12-12: turns with "цей", "пристрою" came out as `ru`). When this happens to a speaker's longer
turns, the speaker's prior becomes Russian too and stops correcting anything: all their turns go to
the Russian branch and the text is garbled. The surzhyk check above repairs speakers whose
Ukrainian prior is still ≥ 0.3; below that the problem remains, and `--langs uk,en` (recorder
accounts: `PATCH /me {"langs": "uk,en"}`) helps when nobody speaks Russian.

### 5. Outputs

See [interfaces.md → Files a job writes](interfaces.md#files-a-job-writes) for every schema.
`transcript.json` meta: `source`, `asr_model`, `lang` (`--lang` value or `auto (<langs found>)`),
`speakers`, `duration_sec`, `utterances`; with `--no-diarize` also `"diarized": false` (absent
otherwise, so a diarized transcript.json is unchanged).

Speaker labels in the readable files: normally every line carries the speaker
(`[00:00:03] Спікер 1: …` in txt, `**[00:00:03] Спікер 1** `uk`: …` in md, `Спікер 1: …` in srt).
With `--no-diarize` there is only one pseudo-speaker, so txt/md/srt leave the label out
(`[00:00:03] …`, `**[00:00:03]** `uk`: …`) and the md header says "без розділення на спікерів";
`transcript.json` keeps the `speaker` field on every utterance. `rt-apply-edits` re-renders with
the same rule (it reads `diarized` from transcript.json).

### 6. Model mode: the local edit and its guard

After the outputs, the parent drops its audio and calls `platform.free_asr_memory()`, then runs
`python -m rt_pipeline.local_edit <out> --model <llm>` as a child. If the child fails, the raw
transcript stays the result, `result.json` says `local_edit_failed: true`, and the edit request
says `raw ASR`.

`local_edit.edit_transcript`:
1. Loads the LLM from the platform (`MlxLLM` on mac, `LlamaCppLLM` on Linux).
2. Splits the utterances into chunks of ≤ `--chunk-words` (600) words. Each chunk is shown as
   rows `i<TAB>speaker<TAB>text` (no language column); an utterance longer than `--split-words`
   (60) words is shown as sentence rows `i.1`, `i.2`, … Prompt = `prompts/correct_local.md` +
   the rows + a reminder after the transcript.
3. Generates greedily (temperature 0, thinking off), at most `--max-tokens` (1200) per chunk,
   and stops early when the same output line appears three times in a row.
4. Parses JSONL objects `{"i": N, "fix": [["old", "new"], ...]}` or `{"i": N, "drop": true}`
   tolerantly (code fences, prose, `<think>` blocks, trailing commas, a missing closing bracket).
   A chunk with no parsable object but some broken ones counts as a parse failure.
5. Applies each pair through the guard (`guard_pair`); duplicates are skipped. If `old` is not in
   line `i` but in exactly one other line of the chunk, the pair is re-targeted there (index
   drift), otherwise rejected `not-in-chunk`. A `drop` is accepted only for lines of ≤ 3 words.
6. Writes `edits_local.json` (accepted line edits, raw indices) and `edits_local_pairs.json`
   (every pair with its verdict), applies the edits with `edits.apply_edits`, and writes
   `local_edit_log.json`.

Guard rules, in order (first match rejects; `None` = accept):

| Check | Verdict |
|---|---|
| `old` empty or equal to `new` | `empty/no-op` |
| `old` not in the line | `not-in-line` |
| `new` = `old` with some words removed (same order, punctuation ignored) | accept if `old` ≤ 15 words and ≤ 6 removed, else `delete-too-long` |
| `old` longer than `--max-old-words` (5) | `old-too-long` |
| `new` empty | accept if `old` ≤ 3 words or all fillers (е-е, эм, ну, uh, um, …), else `delete-too-long` |
| `new` more than 2 words longer than `old` | `new-too-long` |
| mostly Latin → mostly Cyrillic | `latin->cyrillic (translation)` |
| mostly Cyrillic → mostly Latin, `old` > 2 words | `cyrillic->latin phrase (translation)` |
| same words, other order | `reorder` |
| adds Ukrainian-only letters to a Russian line (or vice versa), or removes them | `uk<->ru switch (translation)` |
| a word changes alphabet and its transliteration similarity is < 0.5 | `alphabet change that sounds different (translation)` |
| fewer English words than before | `fewer English words (translation)` |
| transliterated similarity < `--min-sim` (0.5) | `sounds different (<0.5)` |
| only word endings change (common prefix ≥ 4, ≤ 3 trailing letters differ) | `inflection-only` (unless `--allow-inflection`) |

Measured on 19 eval samples: Qwen3.5 9B moves tolerant WER 13.1 → 12.8 % (a safe but small
gain; an agent post-edit reaches 8.2 %).

### 7. Edit request

`outputs.write_edit_request` reads the *current* `transcript.json` (already locally edited in
model mode) and writes `edit_input.tsv` with each line's raw index (`orig_i` when present), the
rules (`prompts/correct.md` → `edit_rules.md`), `edit_confidence.tsv` (low-confidence words, or
removes a stale one) and `edit_request.json`. In model mode lines the local model dropped do not
appear in `edit_input.tsv`.

## Word confidence

Computed during ASR, written to `word_confidence.json`, never in the transcript (the transcript
files are byte-identical with and without it). `RT_WORD_CONFIDENCE=0` turns it off (~10 % of
processing time).

- **Whisper** (MLX and openai-whisper): after the normal decode, one teacher-forced forward pass
  per 30-s window (`seek`) over the decoded text tokens gives each token's probability given the
  audio. Tokens are grouped into words with the tokenizer's own word split and Whisper's
  punctuation merge (`PREPEND = "'“¿([{-`, `APPEND = "'.。,，!！?？:：”)]}、`); a word scores the
  mean of its token probabilities. `word_timestamps=True` is not used because it would shift window
  boundaries and could change the text.
- **Parakeet TDT** (transformers `HfTdt`): a hook on `_update_model_kwargs_for_generation` records,
  for each greedy decoding step, the softmax maximum of the joint network's token logits (the
  decisions are unchanged). The recorded tokens must equal the decoded sequence and the words
  must reproduce the text exactly, otherwise that call reports no scores. SentencePiece pieces
  are grouped into words at `▁`.
- The base `MlxParakeet` backend (mac `parakeet` alias) and `HfWhisper` report no scores.
- Any error in scoring is logged once per error type (`word confidence unavailable (...)`) and
  only drops the scores (`confidence_hooks.add_words_safely`).
- Thresholds `LOW_CONF = {"whisper": 0.8, "parakeet": 0.8}` (`confidence.py`) decide what goes
  into `edit_confidence.tsv`. The two models' scales are not comparable.

Evaluation of the scores: [word-confidence.md](word-confidence.md).

## Internal interfaces

### Platform (`platforms/base.py`)

```python
class Platform(ABC):
    name: str                    # "mac" | "linux"
    implemented: bool            # true for both (kept for /health); other OSes have no class
    vendor: str                  # apple | amd | nvidia | cpu
    torch_device: str            # mps | cuda | cpu (in-process torch models)
    diar_fallback: str | None    # retry device when diarization fails
    default_asr: str = "hybrid"
    default_llm: str = "qwen3.5-9b"
    llm_aliases: dict[str, str]  # alias -> repo
    diar_device -> str           # property, default torch_device
    def asr_backends(self) -> list[str]            # names accepted by make_backend
    def make_backend(self, name, beams=1) -> AsrBackend
    def free_asr_memory(self) -> None              # before the local LLM loads
    def load_llm(self, name) -> LocalLLM
    def gpu_info(self) -> dict                     # never raises
    def extra_pins(self) -> dict                   # checkpoint digests, GGUF, llama.cpp tag
    def describe(self, full=False) -> dict         # --platform-info, /health, result.json
```

`describe(full=True)` returns `platform, implemented, vendor, torch_device, diar_device,
default_asr, asr_backends, default_llm, llms, gpu, packages, ffmpeg, models`.

### AsrBackend

```python
has_lid: bool
lang_probs(audio, allowed) -> {lang: prob}                 # only if has_lid; renormalised over allowed
transcribe(audio, lang, prompt) -> [segment]               # audio = float32 16 kHz numpy array
prefetch(items) -> None                                    # optional batch pre-pass (Hybrid)
segment = {"text": str, "no_speech_prob"?: float, "avg_logprob"?: float,
           "words"?: [[word, p, model], ...]}
```

| Name | mac | Linux |
|---|---|---|
| `hybrid` (default) | MLX Whisper turbo + Parakeet UK (child) | openai-whisper turbo + Parakeet UK (in process) + GigaAM-v4 (child) |
| `turbo` | `MlxWhisper` `mlx-community/whisper-large-v3-turbo` | `TorchWhisper("turbo")` |
| `large` | `MlxWhisper` `mlx-community/whisper-large-v3-mlx` | – |
| `hf-large` | `HfWhisper` `openai/whisper-large-v3` | same |
| `whisper-uk` | `HfWhisper` `ihnatov-yuri/whisper-large-v3-turbo-uk` | same |
| `parakeet` | `MlxParakeet` `mlx-community/parakeet-tdt-0.6b-v3` | – |
| `parakeet-uk` | `HfTdt` `ihnatov-yuri/parakeet-tdt-0.6b-v3-uk` | same |
| `gigaam` (only inside `hybrid`) | `GigaAM` `ai-sage/GigaAM-v4`, not used by default | same class, default for Russian |

Only the `hybrid` components are pinned in `MODEL_REVISIONS`; the other backends are for
experiments. `HfWhisper` uses `--beams` and splits audio longer than 28 s at the quietest 100 ms;
`HfTdt` splits at 60 s. `TorchWhisper` loads fp16 weights with fp32 LayerNorms on a GPU (fp32 on
CPU) from `$RT_CACHE_DIR/whisper`.

### LocalLLM

```python
repo: str
chat_prompt(user_text) -> str                 # model chat template, thinking switched off
stream(prompt, max_tokens) -> Iterator[str]   # greedy (temperature 0) text pieces
peak_memory_gb() -> float
```

`MlxLLM` (mac): `mlx_lm.load(pinned(repo))`, `enable_thinking=False` for Qwen, `make_sampler(temp=0.0)`,
peak = `mx.get_peak_memory()`. `LlamaCppLLM` (Linux): below.

### Hybrid router (`backends/hybrid.py`)

```python
Hybrid(primary, alt: str, alt_langs=("uk", "en"), isolate=True,
       free_primary=None, make_alt=None, after_alt=None, ru=None)
```

- `lang_probs` → primary's.
- `prefetch(items)`: the items whose chosen language (`it["lng"]`) is in `alt_langs` are
  transcribed by the alt backend up front; results are cached by `id(chunk)`. `isolate=True`
  (mac) runs the `asr` worker; `isolate=False` (Linux) builds the backend with
  `make_alt()`, uses it once, deletes it and calls `after_alt()` (`torch.cuda.empty_cache`).
- `transcribe` returns the cached result for a prefetched chunk, otherwise the primary's.
- `ru` (`gigaam`): backend for the Russian turns, always in a child process without network.
- Any alt failure → logged, `None`, those turns go to the primary.

### Child workers (`python -m rt_pipeline.workers`)

| Command | Input | Output | Used by |
|---|---|---|---|
| `diarize WAV OUT_JSON [--device D] [--speakers N] [--min-speakers N] [--max-speakers N]` | 16 kHz wav; token in env `HF_TOKEN` | `OUT_JSON` = `{"exclusive": [[s, e, spk], ...], "regular": [...]}` | `diarize.py`, every platform |
| `asr BACKEND IN_NPZ OUT_JSON` | `.npz` from `np.savez(*chunks)` (`arr_0`, `arr_1`, … in order) | `OUT_JSON` = `[{"text": str, "words": [[word, p, model], ...], "times": [[word, start_s], ...]}, ...]`, one per array | `Hybrid`: `gigaam` (Linux), `parakeet-uk` (mac) |

Both run with the same interpreter (`sys.executable`). Exit code 0 = success; anything else is a
failure (diarize: the pipeline retries on the fallback device, then fails the job; asr: those
turns fall back to Whisper). The asr worker's files live in a temporary folder that is removed
afterwards.

### llama-server protocol (`llm/llamacpp.py`)

Binary: `RT_LLAMA_SERVER` (Docker: `/opt/llama/llama-server`, built in the image), else
`$RT_CACHE_DIR/llama.cpp/b13024/llama-server` (installed by `install-linux.sh --llm`), else `llama-server` on `PATH`. Weights: `GGUF_MODELS` via
`hf_hub_download` at the pinned commit.

Start:
```
llama-server -m <gguf> --host 127.0.0.1 --port <free port> --api-key-file <0600 temp file>
             -c 8192 --parallel 1 -ngl 999 --jinja --reasoning-budget 0 --no-webui
```
stdout and stderr go to the pipeline's stderr (the job log). Readiness: `GET /health` every 0.5 s
until 200 (503 while loading), up to 600 s; the key file is removed once the server is ready.

Requests (all with `Authorization: Bearer <key>`):

| Call | Request | Response used |
|---|---|---|
| `chat_prompt` | `POST /apply-template` `{"messages": [{"role": "user", "content": ...}], "chat_template_kwargs": {"enable_thinking": false}}` | `prompt` |
| `stream` | `POST /completion` `{"prompt", "n_predict": max_tokens, "temperature": 0, "top_k": 1, "seed": 0, "cache_prompt": true, "stream": true}` | server-sent events `data: {"content", "stop", "tokens_predicted"}` |

`stream` re-splits every `content` so that each newline ends a piece (the local edit's
repeated-line stop checks `piece.endswith("\n")`). Closing the generator closes the HTTP
connection, which stops generation. Memory peak comes from `gpu_mem.PeakSampler`: device-wide
VRAM in use (amdgpu sysfs `mem_info_vram_used`, else `nvidia-smi`) sampled every 0.5 s, minus the
first reading. The server is stopped with terminate → 10 s → kill on close / exit.
