#!/usr/bin/env bash
set -eo pipefail

uv export --locked --all-groups --no-emit-project --no-hashes --output-file "$RUNNER_TEMP/security-requirements.txt"
# Pillow 13.0.0 has no fix yet. Only ImageMath integer division/modulo is affected.
# Re-audit on any dependency change, ImageMath reference or 2027-01-05 UTC.
audit_args=()
if [[ "$(date -u +%F)" < 2027-01-05 ]] &&
   echo '096d34806adb37d72baf3a8f78ff6f426bbcafb87f72070f383412d7218d0def  uv.lock' | sha256sum -c -; then
  grep_status=0
  git grep -qiE 'ImageMath|_imagingmath' -- '*.py' || grep_status=$?
  if [[ "$grep_status" == 1 ]]; then
    echo "::warning::Temporary Pillow CVE-2026-137940 exception expires 2027-01-05 UTC"
    audit_args+=(--ignore-vuln CVE-2026-137940)
  fi
fi
uv run pip-audit --strict --no-deps --disable-pip --desc "${audit_args[@]}" --requirement "$RUNNER_TEMP/security-requirements.txt"
