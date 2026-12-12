#!/bin/sh
# Builds dist/chrome (Load unpacked) and dist/firefox (about:debugging → Load Temporary Add-on → manifest.json).
# RT_RECORDER_SERVER=https://… puts that address into the settings page.
set -eu
cd "$(dirname "$0")"
server=${RT_RECORDER_SERVER:-}
case "$server" in ""|https://*) ;; *) echo "RT_RECORDER_SERVER must start with https://" >&2; exit 1 ;; esac
for b in chrome firefox; do
  rm -rf "dist/$b" && mkdir -p "dist/$b"
  cp -R src/page src/content src/popup src/options src/background "dist/$b/"
  cp "src/manifest.$b.json" "dist/$b/manifest.json"
  # the page part and the background compare these: Firefox may run a new page with an old background
  v=$(sed -n 's/.*"version": "\([^"]*\)".*/\1/p' "src/manifest.$b.json")
  for f in content/bridge.js background/bg.js; do
    sed "s/__VERSION__/$v/" "src/$f" > "dist/$b/$f"
  done
  sed "s|__SERVER__|$server|" src/options/options.js > "dist/$b/options/options.js"
done
echo "built: $(pwd)/dist/chrome  $(pwd)/dist/firefox"
