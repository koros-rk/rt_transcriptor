#!/bin/sh
# Builds dist/chrome (Load unpacked) and dist/firefox (about:debugging → Load Temporary Add-on → manifest.json).
set -eu
cd "$(dirname "$0")"
for b in chrome firefox; do
  rm -rf "dist/$b" && mkdir -p "dist/$b"
  cp -R src/page src/content src/popup src/options src/background "dist/$b/"
  cp "src/manifest.$b.json" "dist/$b/manifest.json"
done
echo "built: $(pwd)/dist/chrome  $(pwd)/dist/firefox"
