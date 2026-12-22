# rt-recorder (browser extension)

Records the audio of your own Google Meet and Zoom (web client) meetings in Chrome or Firefox and
sends it to your rt-transcriptor server, which assembles it, transcribes it and keeps it for 14
days. Design: [docs/design/recorder-extension.md](../docs/design/recorder-extension.md); server
API: [docs/interfaces.md → Public API](../docs/interfaces.md#public-api-recorder-extension-bot-front).

What it records: every other participant (remote WebRTC audio; on Zoom also what the page plays
through WebAudio) and your own microphone as the meeting uses it, so muting yourself in the
meeting mutes you in the recording. Nothing is recorded until you press Record.

## Build and install

```bash
recorder/build.sh
```

- **Chrome:** published in the [Chrome Web Store](https://chromewebstore.google.com/detail/ihmnclfennamdpbgpmagieikclpfgikc) (0.3.7, 2026-12-16; no server address inside:
  people type it once). A local build: `chrome://extensions` → Developer mode → Load unpacked → `recorder/dist/chrome`.
- **Firefox (128+):** `about:debugging#/runtime/this-firefox` → Load Temporary Add-on →
  `recorder/dist/firefox/manifest.json` (until Firefox restarts). For a permanent install sign
  it as an unlisted add-on with your own addons.mozilla.org API key (it is not published):
  ```bash
  npx web-ext lint -s recorder/dist/firefox
  npx web-ext sign -s recorder/dist/firefox --channel unlisted --api-key "$AMO_JWT_ISSUER" --api-secret "$AMO_JWT_SECRET"
  ```
  The signed `.xpi` installs by opening it in Firefox. Lint state on 2026-12-12: 0 errors, 0 warnings.

Then open the extension's settings, enter the server address (`https://…`; `http://` only for
`127.0.0.1`/`localhost`), your login and password. The password is sent once and not stored; the
extension keeps a session token. The server admin creates users with `rt-server users add NAME`.

`RT_RECORDER_SERVER=https://… recorder/build.sh` puts the address into the settings page: people then type
only login and password (the Telegram bot hands out such a build).

## Use

- On a meeting page a small **● Record / ■ Stop** control sits bottom-left; the toolbar popup has
  the same buttons, the state of the tab and your recent recordings (download md/txt/srt, delete).
- Audio is sent in 10-second packets. If the network drops, packets wait in the extension
  (IndexedDB) and are sent later, also after a browser restart.
  They go only to the server and user they were recorded for: after a switch to another login they
  wait until you log in as that user again (at most 14 days).
- When the call ends (you leave, are removed, or the host ends it) a panel with **■ Stop
  recording** and **Keep recording** appears on the final screen; without an answer the
  recording stops after 20 seconds. Coming back into the call cancels it.
- A recording is at most 2 hours long; the control shows the last 5 minutes, then it stops.
- Closing the tab ends the recording; what was recorded is still sent.
- Not logged in, or the server is down when you press Record: the recording is saved as a local
  `.webm` file instead. It lives in the page until Stop, so the browser asks before closing the tab.
- If the control says "reload the page to enable", reload the meeting tab once (the hook must be
  in place before the meeting starts its audio).

## Layout

```
src/page/capture.js        page hook (runs in the page, world MAIN)
src/content/bridge.js      on-page control, 10-s packets, local fallback
src/background/bg.js       session tokens, IndexedDB upload queue, finish
src/popup/, src/options/   toolbar popup, settings (server, login)
src/manifest.*.json        Chrome / Firefox manifests (build.sh picks one)
tests/hook_logic.test.mjs  hook decisions with a fake browser (Node only, silent)
tests/test_hook.py         hook in Chrome + Firefox (pytest, Playwright)
tests/test_extension.py    whole extension in Chromium + Firefox against a stub server
tests/e2e_extension.py     extension → local rt-server → transcript (manual run)
```

## Tests

```bash
uv run --no-project --with playwright==1.66.0 playwright install chromium firefox   # once
uv run --no-project --with playwright==1.66.0 --with pytest pytest -q recorder/tests   # about 6 min
```

These browser tests may play their test tones aloud in Firefox. Without a browser or any sound, the
hook's decisions (mute, which sources are mixed) are checked by:

```bash
node --test recorder/tests/hook_logic.test.mjs
```

In Firefox the settings page and the popup are not covered (Playwright cannot open them there).
