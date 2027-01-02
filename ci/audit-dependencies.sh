#!/usr/bin/env bash
set -eo pipefail

uv export --locked --all-groups --no-emit-project --no-hashes --output-file "$RUNNER_TEMP/security-requirements.txt"
# Pillow 13.0.0 has no fix yet. Only ImageMath integer division/modulo is affected.
# Re-audit on any dependency change, ImageMath reference or 2027-01-05 UTC.
audit_args=()
if [[ "$(date -u +%F)" < 2027-01-05 ]] &&
   echo '6dcfdf2788ddc53a452a0ba0b4d13ba12676cebcc5f27a9e55aa7c105c387045  uv.lock' | sha256sum -c -; then
  grep_status=0
  git grep -qiE 'ImageMath|_imagingmath' -- '*.py' || grep_status=$?
  if [[ "$grep_status" == 1 ]]; then
    echo "::warning::Temporary Pillow CVE-2026-137940 exception expires 2027-01-05 UTC"
    audit_args+=(--ignore-vuln CVE-2026-137940)
  fi
fi
uv run pip-audit --strict --no-deps --disable-pip --desc "${audit_args[@]}" --requirement "$RUNNER_TEMP/security-requirements.txt"
