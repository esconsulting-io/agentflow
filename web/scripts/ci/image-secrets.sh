#!/usr/bin/env bash
# Fails if GH_PACKAGES_TOKEN is anywhere in the given images (layers, config, history, attestations) or files.
# An image is a local image name or an OCI layout directory, whose platforms are all checked.
# Usage: GH_PACKAGES_TOKEN=... image-secrets.sh <image|layout>... [-- <file>...]
set -euo pipefail
: "${GH_PACKAGES_TOKEN:?}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# The token as is, and base64-encoded the way a registry Basic credential would carry it.
{ printf '%s\n' "$GH_PACKAGES_TOKEN"; printf '%s' "$GH_PACKAGES_TOKEN" | base64 -w0; echo; } > "$work/patterns"

check() { # <label>, content on stdin
  local found=0
  grep -acFf "$work/patterns" > /dev/null || found=$?
  case $found in
    0) echo "::error::GH_PACKAGES_TOKEN found in $1"; exit 1 ;;
    1) ;;
    *) echo "::error::Could not search $1"; exit 1 ;;
  esac
}

blobs=0
check_layout() { # <directory> <label>
  local blob magic before=$blobs
  while IFS= read -r -d '' blob; do
    magic=$(head -c 4 "$blob" | od -An -tx1 | tr -d ' \n')
    case $magic in
      1f8b*) gzip -dc "$blob" | check "$2 ${blob#"$1/"}" ;;
      28b52ffd) echo "::error::$2 has a zstd layer, which this check cannot read"; exit 1 ;;
      *) check "$2 ${blob#"$1/"}" < "$blob" ;;
    esac
    blobs=$((blobs + 1))
  done < <(find "$1" -type f -print0)
  if [ "$blobs" = "$before" ]; then echo "::error::$2 has no content to check"; exit 1; fi
}

while [ $# -gt 0 ] && [ "$1" != -- ]; do
  if [ -d "$1" ]; then
    check_layout "$1" "$1"
  else
    mkdir "$work/image"
    docker save "$1" | tar -x -C "$work/image"
    docker history --no-trunc "$1" | check "the history of $1"
    check_layout "$work/image" "$1"
    rm -rf "$work/image"
  fi
  shift
done
[ $# -eq 0 ] || shift
for file in "$@"; do check "$file" < "$file"; done
echo "GH_PACKAGES_TOKEN is absent from $blobs image blobs and $# files."
