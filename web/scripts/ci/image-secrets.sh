#!/usr/bin/env bash
# Fails if GH_PACKAGES_TOKEN is anywhere in the given local images (layers, config, history, attestations) or files.
# Usage: GH_PACKAGES_TOKEN=... image-secrets.sh <image>... [-- <file>...]
set -euo pipefail
: "${GH_PACKAGES_TOKEN:?}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# The token as is, and base64-encoded the way a registry Basic credential would carry it.
{ printf '%s\n' "$GH_PACKAGES_TOKEN"; printf '%s' "$GH_PACKAGES_TOKEN" | base64 -w0; echo; } > "$work/patterns"

check() { # <label>, content on stdin
  if grep -aqFf "$work/patterns"; then echo "::error::GH_PACKAGES_TOKEN found in $1"; exit 1; fi
}

blobs=0
while [ $# -gt 0 ] && [ "$1" != -- ]; do
  mkdir "$work/image"
  docker save "$1" | tar -x -C "$work/image"
  docker history --no-trunc "$1" | check "the history of $1"
  while IFS= read -r -d '' blob; do
    if gzip -t "$blob" 2>/dev/null; then gzip -dc "$blob"; else cat "$blob"; fi | check "$1 ${blob#"$work/image/"}"
    blobs=$((blobs + 1))
  done < <(find "$work/image" -type f -print0)
  rm -rf "$work/image"
  shift
done
[ $# -eq 0 ] || shift
for file in "$@"; do check "$file" < "$file"; done
echo "GH_PACKAGES_TOKEN is absent from $blobs image blobs and $# files."
