#!/usr/bin/env bash
# Install JavaScriptCore, which SugarBun links.
#
# `apt-get update` takes about 7 s to install one 8 MB package, so this downloads the package named in
# javascriptcoregtk.sha256 from Ubuntu's archive and installs it only if its SHA-256 matches. Ubuntu deletes a
# version from the archive when it publishes the next one. Then, or if anything else goes wrong, `apt-get` installs the
# current version and the job shows a warning: pin that version's file name and hash (`apt-cache show`) to be fast again.
set -euo pipefail

pin="$(dirname "${BASH_SOURCE[0]}")/javascriptcoregtk.sha256"
archive="${JAVASCRIPTCORE_ARCHIVE:-https://archive.ubuntu.com/ubuntu/pool/main/w/webkit2gtk}"
directory="$(mktemp -d)"
trap 'rm -rf "$directory"' EXIT

install_pinned() {
  local name
  name="$(awk '{print $2}' "$pin")" || return 1
  curl -fsSL --retry 2 --connect-timeout 5 --max-time 30 -o "$directory/$name" "$archive/$name" || return 1
  (cd "$directory" && sha256sum --strict -c -) < "$pin" || return 1
  # If the machine lacks a dependency that apt cannot find, apt fails before it changes anything.
  sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 \
    apt-get install -y --no-install-recommends "$directory/$name" || return 1
}

if install_pinned; then
  echo "Installed the pinned JavaScriptCore"
  exit 0
fi
echo "::warning file=.github/actions/install-sugarbun/javascriptcoregtk.sha256::The pinned JavaScriptCore could not be installed; using apt-get"
timeout 120s sudo apt-get -o Acquire::Retries=2 update
timeout 180s sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libjavascriptcoregtk-6.0-1
