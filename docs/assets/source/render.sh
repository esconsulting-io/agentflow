#!/usr/bin/env bash
# Render the README graphics at 2x with headless Chrome. Set CHROME to use another binary.
set -euo pipefail
cd "$(dirname "$0")"
chrome="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
profiles="$(mktemp -d)"
trap 'rm -rf "$profiles"' EXIT

render() { # source, output, width, height
  "$chrome" --headless=new --user-data-dir="$profiles/$(basename "$2")" --hide-scrollbars \
    --force-device-scale-factor=2 --virtual-time-budget=10000 --window-size="$3,$4" \
    --screenshot="$PWD/$2" "file://$PWD/$1"
}

render hero.html ../brand/hero.png 1200 520
render hero.html ../brand/hero-mobile.png 640 720
render architecture.html ../diagrams/architecture.png 1200 1194
render architecture.html ../diagrams/architecture-mobile.png 640 2282
