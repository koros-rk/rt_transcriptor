You prepare a recognition hint for a speech-to-text model (Whisper "initial prompt").

Input on stdin: a rough draft transcript of one recording, one utterance per line:
`index<TAB>speaker<TAB>language<TAB>text`. The draft contains recognition errors.

Write ONE short hint (max 60 words) that will be fed to the recogniser before the audio:
- Written in the main language of the recording (Ukrainian / Russian / English), as natural
  sentence(s) in the same register as the speakers.
- Contains the proper names (people, companies, products, places) and the domain terms that
  occur in the recording, spelled correctly. Infer the correct spelling from context when the
  draft garbles them (e.g. a product name heard three different ways -> its real spelling).
- English technical terms that speakers say in English go in Latin script, exactly as they would
  be written (pull request, deploy, staging, Kubernetes, CI/CD), not transliterated.
- Do not invent names or terms that are not supported by the draft.
- Do not summarise the content.

Output only the hint text, nothing else.
