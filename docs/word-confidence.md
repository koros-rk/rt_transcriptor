# Per-word confidence (2026-12-06)

Goal: tell the post-edit (agent or local model) which words the recogniser was unsure about,
without touching the transcript itself.

## What is produced

- `word_confidence.json` next to the transcript: for every raw utterance (same index as
  `transcript.json` / `edit_input.tsv`) its words as `[word, p, model]`. The words joined with
  spaces are exactly the raw line's text. `p` is the mean token probability (0..1) from the model
  that recognised the word (`whisper` for Russian turns, `parakeet` for Ukrainian/English).
- `edit_confidence.tsv` and the `low_confidence` field of `GET /jobs/{id}/edit-request` / MCP
  `get_edit_request`: per raw line the words with `p < low_threshold` (0.8 for both models).
- The transcript files are byte-identical with and without confidence (mac regression: fl05,
  vn02, and the whole eval set: WER-tol 13.29 % unchanged). `RT_WORD_CONFIDENCE=0` turns it off.

## How the scores are computed

- Whisper (MLX on mac, openai-whisper on Linux/Windows): after the normal decode, one
  teacher-forced forward pass per 30-s window over the decoded text tokens (same quantity as
  Whisper's own word `probability`, without `word_timestamps=True`, which would move window
  boundaries and could change the text). Tokens → words by the tokenizer's word split and
  Whisper's punctuation merge. MLX and PyTorch scores agree within ~0.02.
- Parakeet TDT (transformers): the probability of each emitted token is read from the joint
  network's token logits during greedy decoding (hook on `_update_model_kwargs_for_generation`,
  decisions unchanged); the recorded tokens are checked against the output, SentencePiece
  pieces → words. Any mismatch or error drops the scores for that call, never the transcript.
- Cost: RTF 0.076 → 0.085 on the mac eval set.

## Does a low score mean an error? (eval set, 21 samples, verbatim references)

A word counts as wrong when its tolerant-normalised form (the WER-tol normalisation) is not an
exact match in the jiwer alignment. Deleted reference words cannot be flagged by any word score.

| model | words | wrong | AUROC | p < 0.8: flagged | of them wrong | errors caught |
|---|---|---|---|---|---|---|
| Parakeet | 7105 | 10.4 % | 0.81 | 9.9 % | 41.6 % | 39.2 % |
| Whisper | 1366 | 9.7 % | 0.83 | 12.8 % | 35.4 % | 46.6 % |

Parakeet below 0.5: 61 % wrong (1 % of words). A flagged word is ~4x more likely to be wrong
than an average one: a useful "look here first" signal, not a verdict.

## Not done yet

- Blind A/B of the agent post-edit with and without `low_confidence` (the rule text in
  `prompts/correct.md` was extended; its effect on the final WER is not measured yet).
- Using the scores in the local-LLM edit (model mode) and in the hallucination filter.
