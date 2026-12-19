#!/usr/bin/env bash
# Builds the image for every published platform once, checks that exact build for the package token, then pushes the
# same bytes. A build or check that fails pushes nothing.
# Usage: GH_PACKAGES_TOKEN=... push-image.sh <registry/name:tag> <context> [docker buildx build options]
set -euo pipefail
image=$1 context=$2
shift 2
scripts=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

built=0
docker buildx build --progress=plain --platform linux/amd64,linux/arm64 \
  --secret id=GH_PACKAGES_TOKEN,env=GH_PACKAGES_TOKEN "$@" \
  --metadata-file "$work/metadata.json" --output "type=oci,dest=$work/layout,tar=false" "$context" > "$work/build.log" 2>&1 || built=$?
if [ "$built" != 0 ]; then
  "$scripts/image-secrets.sh" -- "$work/build.log"
  tail -n 100 "$work/build.log"
  exit "$built"
fi
"$scripts/image-secrets.sh" "$work/layout" -- "$work/build.log"

digest=$(jq -er '."containerimage.digest"' "$work/metadata.json")
docker buildx imagetools create --tag "$image" "oci-layout://$work/layout@$digest"
pushed=$(docker buildx imagetools inspect "$image" --format '{{.Manifest.Digest}}')
if [ "$pushed" != "$digest" ]; then echo "::error::Pushed $pushed, but checked $digest"; exit 1; fi
echo "Pushed $image@$digest"
