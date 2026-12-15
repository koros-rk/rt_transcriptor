# Signed releases

`rt-recorder-firefox-<version>.xpi`: the Firefox build signed by Mozilla (addons.mozilla.org,
self-distributed, add-on ID `{26d692e0-180b-4275-a05b-fb4184351782}`), built by `recorder/build.sh`
without `RT_RECORDER_SERVER`, so it holds no server address. The Telegram bot image copies it and
hands it out instead of the unsigned Firefox `.zip`; people then type the server address once.

New version: raise `version` in both manifests, `recorder/build.sh`, sign `recorder/dist/firefox`
with your own AMO key (`npx web-ext sign -s recorder/dist/firefox --channel unlisted …`, see
[../README.md](../README.md)), put the `.xpi` here under the name above and delete the old one. A version signed through
the AMO website is fetched with `python3 recorder/release/fetch_signed.py recorder/release`
(same `WEB_EXT_API_KEY` / `WEB_EXT_API_SECRET`).
