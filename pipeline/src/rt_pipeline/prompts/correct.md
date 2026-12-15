# Post-edit: ASR transcript -> clean readable transcript

Input: the ASR transcript, one utterance per line: `index<TAB>speaker<TAB>language<TAB>text`.
Speakers may use Ukrainian, Russian and English, switch between them, and mix English
technical terms into Ukrainian/Russian speech. The ASR output is close to verbatim and
contains recognition errors.

Goal: a READABLE transcript that conveys exactly what each person said, in their own words.
Not a summary, not a translation, not a style edit.

Do:
1. Fix clear recognition errors, using the whole conversation as context:
   - a word misheard into a similar-sounding wrong word that makes no sense in context;
   - garbled fragments / nonsense tokens when the intended words are clear from context
     (if not clear, keep them as they are);
   - words forced into the wrong script and broken into nonsense (a Russian/Ukrainian word
     rendered as Latin gibberish, or an English term rendered as a meaningless Cyrillic string);
   - names of people, companies, products and places spelled inconsistently: use the most
     plausible spelling everywhere;
   - an utterance that is an obvious hallucination unrelated to the conversation
     (e.g. "Thanks for watching", "Продолжение следует") -> empty text.
2. Make it readable without changing the content:
   - remove hesitation fillers (е-е, а-а, м-м, эм, uh, um) and filler words that carry no
     meaning in that place: "там", "от", "так" repeated between hesitations in the middle of
     a phrase;
   - KEEP discourse words that open or connect a phrase ("Ну, …", "А …", "От …", "Ще …",
     "Тоді …", "So, …", "Well, …"): they are part of how the person speaks;
   - remove false starts, stutters and immediate repetitions; for a self-correction keep only
     the corrected version;
   - an utterance that is only a backchannel ("Угу.", "Ага.", "Mm-hmm.") -> empty text; but a
     short reply that answers a question ("Yeah.", "Так.", "Ні.") is content — keep it.
3. If a line clearly contains words of two different speakers (e.g. an answer inside the
   question), do not split or move text; append " [інший спікер?]" at the place where it
   changes so the reader can check it.
4. If your edit changed the language of a line (e.g. ASR wrote a Ukrainian phrase in Russian
   and you restored the Ukrainian words), add `"lang": "uk"` (or ru/en) to that entry.

Do NOT:
- translate, or change the language a speaker used (Russian stays Russian, surzhyk stays
  surzhyk); English terms may stay in whichever script the ASR used unless garbled;
- paraphrase, summarise, reorder, merge or split utterances, or add words that were not said;
- "improve" grammar or style beyond removing the disfluencies above;
- "correct" the speaker's own surzhyk, Russianisms, colloquial or regional words ("утро",
  "прогулки", "привик", "по поводу", "вообще") — that is how they speak, not an ASR error;
- change numbers between digits and words.

Low-confidence words (if the request has them: `edit_confidence.tsv` / `low_confidence`,
`index<TAB>word(p) ...`, p = recogniser confidence 0..1): about 4 in 10 of them are wrong, versus
1 in 10 of all words, and they hold ~40 % of the errors. Check them first: misheard names, terms
and word endings hide there. Change one only when the context shows the correct word; never
just because it is listed. Unlisted words can be wrong too.

Unclear places (if the request has them: `edit_unclear.tsv` / `unclear`, `index<TAB>fragment`): parts
of a line where several neighbouring words were unsure. Handle each of them:
- the context (this and other lines, the domain terms) shows what was said, and it sounds like the
  fragment → write those words;
- the fragment is nonsense and you cannot tell what was said → replace exactly that fragment with
  `[нерозбірливо]`; keep the rest of the line;
- the fragment already makes sense → leave it.
About a third of the listed places are right as they are. `[нерозбірливо]` only replaces a listed
fragment; never use it anywhere else.

Domain terms (if the request has them: `edit_terms.txt`): the right spelling of names and terms
these speakers use. When a garbled fragment sounds like one of them and the context fits, write
that term. Never insert a term that does not sound like what is in the line.

When unsure whether something is an ASR error, leave it.

Output ONLY a JSON array with the lines you changed:
[{"i": 3, "text": "full new text of line 3"}, {"i": 17, "text": ""}, {"i": 21, "text": "...", "lang": "uk"}]
