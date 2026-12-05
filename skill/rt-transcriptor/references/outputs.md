# Outputs of a job (`<data>/jobs/<id>/out/`, or `-o DIR` of `rt-transcribe`)

| File | When | Content |
|---|---|---|
| `transcript.md` | always | `# Транскрипція: <file>` header, then `**[HH:MM:SS] Спікер N** \`lang\`: text` per utterance |
| `transcript.txt` | always | `[HH:MM:SS] Спікер N: text` |
| `transcript.srt` | always | subtitles, one cue per utterance (`Спікер N: text`) |
| `transcript.json` | always | see schema below; the CURRENT version (after any applied edits) |
| `transcript_raw.json` | after the first applied edit (model mode always) | the untouched ASR transcript; edit indices refer to it |
| `transcript_raw.prev.json` | after a rerun | raw transcript of the previous ASR run |
| `<input name>.mp3` | unless `no_mp3` | extracted audio |
| `edit_request.json` | always | headless hand-off: `{task, state: "raw ASR" \| "already post-edited by local model X", rules, input, output, apply, notes}` |
| `edit_input.tsv` | always | `index<TAB>speaker<TAB>lang<TAB>text` (index = raw utterance index) |
| `edit_rules.md` | always | the readable post-edit rules (`pipeline/src/rt_pipeline/prompts/correct.md`) |
| `edits_local.json` | model mode | the local model's accepted edits (`[{i, text}]`) |
| `edits_local_pairs.json` | model mode | every proposed find→replace pair with its guard verdict (`reject` = reason or null) |
| `local_edit_log.json` | model mode | `{model, load_s, edit_s, out_tokens, edited_lines, pairs, rejected, parse_fail_chunks, peak_gb}` |
| `agent_edits_NNN.json`, `agent_edits.json` | after `POST /edits` | each batch you sent, and all of them together |
| `result.json` | at the end | `{out_dir, mode, edited_by, seconds, files, source, pipeline_version, platform, asr_model, local_edit_failed}` |
| `pipeline_status.json` | while running / done | `{stage, time, ...}` |
| `debug_segments.json` | `debug` option | per chunk: language probabilities, no-speech prob, logprob, dropped |

## transcript.json

```json
{
  "source": "/abs/path/input.mov",
  "asr_model": "hybrid",
  "lang": "auto (en, ru, uk)",
  "speakers": 2,
  "duration_sec": 917.4,
  "edited": true,
  "utterances": [
    {"speaker": "Спікер 1", "start": 0.06, "end": 2.5, "lang": "uk", "text": "Добрий день!", "orig_i": 0}
  ]
}
```

- `lang` per utterance: `uk`, `ru`, `en`, or a combination like `uk+en` when consecutive turns
  of one speaker were merged.
- `orig_i` (present once edited) = index in `transcript_raw.json`; removed lines simply disappear.
- `edited` is true once any edit (local model or agent) was applied.
