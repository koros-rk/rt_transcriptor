# Word confidence

Every job (all platforms, default backends) also says how sure the recogniser was about each
word. The scores live **next to** the transcript, never in it: the transcript files are exactly
what they would be without them.

## Where

| Where | What |
|---|---|
| `out/word_confidence.json` | all words of every raw line with their score |
| `out/edit_confidence.tsv` | only the low-confidence words, one raw line per row |
| `GET /jobs/{id}/edit-request` → `low_confidence`, MCP `get_edit_request()` → `low_confidence` | the same rows as text (`""` when nothing is low or no scores exist) |
| `GET /jobs/{id}/files/word_confidence.json` | the full file over HTTP |

`word_confidence.json`:
```json
{"about": "...", "low_threshold": {"whisper": 0.8, "parakeet": 0.8},
 "utterances": [{"i": 12, "speaker": "Спікер 2",
                 "words": [["Kubernetes", 0.85, "parakeet"], ["скелиться", 0.68, "parakeet"]]}]}
```
- `i` = **raw** utterance index — the same `i` as in `edit_input.tsv`, `apply_edits` and
  `transcript_raw.json` (`orig_i` in an edited `transcript.json`).
- `words` joined with single spaces = that raw line's text (punctuation stays attached).
- `p` (0..1) = the model's mean token probability for the word. `model` = which recogniser
  produced it: `whisper` (Russian turns) or `parakeet` (Ukrainian / English). The two scales are
  **not comparable**: always use `low_threshold[model]`.
- A line from a backend without scores has `"words": []`; no scores at all → no file.

`edit_confidence.tsv` / `low_confidence`: `i<TAB>word(p) word(p) …` for raw lines with at least
one word below its threshold, e.g. `0	Metrix(0.73) скелиться(0.68) list(0.31)`.

## What a low score means (eval set, 21 samples, ~8.5k words, ~10 % wrong)

| | AUROC | flagged (p < 0.8) | of the flagged, wrong | of all wrong words, flagged |
|---|---|---|---|---|
| Parakeet | 0.81 | ~10 % of words | ~42 % | ~39 % |
| Whisper | 0.83 | ~13 % of words | ~35 % | ~47 % |

So a flagged word is about **4× more likely** to be an ASR error than an average word (Parakeet
below 0.5: ~60 %). It is a "look here first" signal, not a verdict: more than half of the
flagged words are right, and about 60 % of the errors are not flagged. Words the recogniser
**dropped** cannot be flagged at all.

## How to use it in the post-edit (headless workflow, step 4)

1. Read the conversation (`input_tsv`) as usual.
2. Go through `low_confidence` line by line: these are where misheard names, terms, numbers and
   word endings hide. For each flagged word, decide from the context (the whole line, the
   speaker's other lines, names/terms the user gave) whether it is wrong and what was said.
3. Change a flagged word **only** when the context shows the correct word. Never replace or
   delete a word just because it is flagged, and never "fix" flagged surzhyk/colloquial words
   (the rules' Do-NOT list still applies).
4. Unflagged words can be wrong too: keep reading normally.
5. Use the flags for the hint pass too (step 3): flagged names/terms in Russian turns are good
   candidates for the ≤ 60-word hint.

Also useful outside the post-edit:
- tell the user which parts of a transcript are least reliable (lines with many flags);
- for a quick quality check of a run: share of flagged words (normal ≈ 10 %; much more = noisy
  audio, crosstalk or the wrong language).

## Lifecycle

- Written at the end of ASR, for the raw transcript. Agent edits (`apply_edits`) and the
  local-model edit (model mode) do **not** update it: indices and words keep referring to the raw
  lines. In model mode the local LLM does not use the scores (yet).
- `rerun_with_hint` recomputes it for the new ASR result (the old file is removed first).
- Off switch for the service or a CLI run: `RT_WORD_CONFIDENCE=0` (environment / service
  settings). Cost when on: ~+10 % processing time.
- If scoring fails for a backend call (it never fails the job), the log has one line
  `word confidence unavailable (...)` and those lines get `"words": []`.

How the scores are computed and validated: `docs/word-confidence.md` in the repo.
