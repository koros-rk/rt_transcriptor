#!/bin/sh
# Builds dist/chrome (Load unpacked) and dist/firefox (about:debugging → Load Temporary Add-on → manifest.json).
set -eu
cd "$(dirname "$0")"
for b in chrome firefox; do
  rm -rf "dist/$b" && mkdir -p "dist/$b"
  cp -R src/page src/content src/popup src/options src/background "dist/$b/"
  cp "src/manifest.$b.json" "dist/$b/manifest.json"
  # the page part and the background compare these: Firefox may run a new page with an old background
  v=$(sed -n 's/.*"version": "\([^"]*\)".*/\1/p' "src/manifest.$b.json")
  for f in content/bridge.js background/bg.js; do
    sed "s/__VERSION__/$v/" "src/$f" > "dist/$b/$f"
  done
done
echo "built: $(pwd)/dist/chrome  $(pwd)/dist/firefox"
