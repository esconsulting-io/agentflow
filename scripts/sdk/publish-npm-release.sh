#!/usr/bin/env bash
# Publish the tested archive. A retry may encounter an already uploaded version.
set -euo pipefail
cd "$1"
lookup=$(mktemp)
trap 'rm -f "$lookup"' EXIT
export npm_config_registry=https://registry.npmjs.org
export npm_config_prefer_online=true

# A successful PUT can precede the public version listing by several minutes.
# Only matching public bytes count as a completed release, including on retries.
wait_for_archive() {
  local target=$1 expected=$2 actual deadline=$((SECONDS + 900))
  while true; do
    if actual=$(npm view "$target" dist.integrity 2>"$lookup") && [[ -n "$actual" ]]; then
      [[ "$actual" = "$expected" ]] || { echo "Published archive differs: $target" >&2; return 1; }
      return 0
    fi
    if [[ -s "$lookup" ]] && ! grep -q E404 "$lookup"; then cat "$lookup" >&2; return 1; fi
    if (( SECONDS >= deadline )); then echo "Timed out waiting for npm to serve $target" >&2; return 1; fi
    sleep 15
  done
}

sdk_available=false
for component in sdk cli; do
  version=$(node -p "require('./release.json').packages.$component.version")
  changed=$(node -p "require('./release.json').packages.$component.changed")
  [[ "$changed" = true ]] || continue
  [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+-rc\.[0-9]+$ ]] || exit 2
  pkg="@es-agentflow/$component"
  archive="es-agentflow-$component-$version.tgz"
  # The SDK's publish can succeed before npm serves the new version on reads.
  # Check the registry only when this run did not already handle the SDK.
  if [[ "$component" = cli && "$sdk_available" = false ]]; then
    sdk_version=$(node -p "require('./release.json').packages.sdk.version")
    npm view "@es-agentflow/sdk@$sdk_version" dist.integrity --registry=https://registry.npmjs.org | grep -q '^sha'
  fi
  local_integrity=$(node -e 'const fs=require("node:fs"),c=require("node:crypto");console.log("sha512-"+c.createHash("sha512").update(fs.readFileSync(process.argv[1])).digest("base64"))' "$archive")
  if ! integrity=$(npm view "$pkg@$version" dist.integrity 2>"$lookup") || [[ -z "$integrity" ]]; then
    if [[ -s "$lookup" ]] && ! grep -q E404 "$lookup"; then cat "$lookup" >&2; exit 1; fi
    # Jobs share a publish concurrency group. A slower older build must not
    # replace a later build already pointed to by the registry's core tag.
    if ! current=$(npm view "$pkg@core" version --registry=https://registry.npmjs.org 2>"$lookup"); then
      grep -q E404 "$lookup" || { cat "$lookup" >&2; exit 1; }
    fi
    if [[ "$current" =~ -rc\.([0-9]+)$ ]] && (( BASH_REMATCH[1] > ${version##*.} )); then
      echo "A newer $pkg release is already available: $current"
      continue
    fi
    if ! npm publish "$archive" --tag core --access public 2>"$lookup"; then
      cat "$lookup" >&2
      # A previous attempt can own this version while npm is still processing it.
      grep -q 'E409' "$lookup" && grep -q 'previously staged version' "$lookup" || exit 1
    fi
    echo "Waiting for npm to serve $pkg@$version"
  fi
  wait_for_archive "$pkg@$version" "$local_integrity"
  if [[ "$component" = sdk ]]; then sdk_available=true; fi
done
