# Quality of the production path

Measured 2026-12-22 on 50 public recordings, 18.7 h (parliament, TEDx, podcasts, YouTube, earnings calls), through the
same steps as production: upload → Modal (pyannote, Parakeet UK, GigaAM-v4) → Claude Haiku 5.5 editor. No terms
list. 50 of 50 finished. Word errors per 100 reference words, weighted by length:

| | files | recognition | after Haiku | readable: recognition | readable: after Haiku |
|---|---|---|---|---|---|
| Ukrainian | 10 | 8.1 | 7.8 | 7.8 | 7.6 |
| English | 10 | 9.0 | 10.5 | 8.4 | 8.5 |
| Russian | 10 | 15.6 | 15.3 | 14.5 | 14.3 |
| uk + en | 5 | 15.5 | 14.1 | 15.0 | 13.7 |
| ru + en | 5 | 15.4 | 14.9 | 15.1 | 14.6 |
| uk + ru | 5 | 15.9 | 15.3 | 14.6 | 14.2 |
| en + ru + uk | 5 | 9.2 | 8.6 | 8.1 | 7.8 |
| **all** | 50 | **11.9** | **11.9** | **11.2** | **11.0** |

**Readable** takes fillers and immediate repeats out of the reference and of both texts alike. The editor removes
them on purpose; the word-for-word references of the five Earnings-21 calls count each as an error (strict 8.2 → 10.8,
readable 8.2 → 8.6).

- **The editor's gain is small but real:** readable −0.06 to −0.47 (95 %, bootstrap over files); 43 files better, 4 worse.
- **Recognition did not change measurably since 2026-12-14** (strict 11.9 then, difference −0.47 to +0.33): Russian is
  better (16.2 → 15.6), ru + en and uk + ru are worse (14.3 → 15.4, 14.6 → 15.9). With five files per group this may be noise.
- The spread is wide: best file 3.7, median 9.3, worst 36.6 (readable). Part of the references are the authors'
  subtitles and have mistakes of their own. Speaker separation was not measured.
- **Cost:** Modal $1.78 + Haiku $0.44, about $0.12 per hour of audio. **Time:** 95 min for the whole set, one file at a
  time; an hour of audio takes 3–5 min on Modal and 1–3 min in the editor.

The recordings, results and scripts are not in the repository: they are on the owner's Mac
(`~/.local/share/rt-transcriptor/qa/prod-2026-12-22/README.md` tells how to repeat the run and compare with it).
