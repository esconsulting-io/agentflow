#!/usr/bin/env bash
# Publish the tested archive. A retry may encounter an already uploaded version.
set -euo pipefail
cd "$1"
lookup=$(mktemp)
trap 'rm -f "$lookup"' EXIT
for component in sdk cli; do
  version=$(node -p "require('./release.json').packages.$component.version")
  changed=$(node -p "require('./release.json').packages.$component.changed")
  [[ "$changed" = true ]] || continue
  [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+-rc\.[0-9]+$ ]] || exit 2
  pkg="@es-agentflow/$component"
  archive="es-agentflow-$component-$version.tgz"
  if [[ "$component" = cli ]]; then
    sdk_version=$(node -p "require('./release.json').packages.sdk.version")
    npm view "@es-agentflow/sdk@$sdk_version" dist.integrity --registry=https://registry.npmjs.org | grep -q '^sha'
  fi
  # An existing version is a successful retry only when its content is identical.
  if integrity=$(npm view "$pkg@$version" dist.integrity --registry=https://registry.npmjs.org 2>"$lookup") && [[ -n "$integrity" ]]; then
    local_integrity=$(node -e 'const fs=require("node:fs"),c=require("node:crypto");console.log("sha512-"+c.createHash("sha512").update(fs.readFileSync(process.argv[1])).digest("base64"))' "$archive")
    [[ "$integrity" = "$local_integrity" ]] || { echo "Published archive differs: $pkg@$version"; exit 1; }
  else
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
    npm publish "$archive" --registry=https://registry.npmjs.org --tag core --access public
  fi
done
