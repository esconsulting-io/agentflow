#!/usr/bin/env bash
# Put the SugarBun source the Docker image builds from (the `sugarbun-source` build context) at the commit pinned in
# agentflow_core/sandbox/sugarbun.ref. Compose reads it from .sugarbun-source unless SUGARBUN_SOURCE_DIR names another checkout, in
# which case this script leaves that checkout alone. SugarBun is public, so no token is needed.
set -euo pipefail

cd "$(dirname "$0")/.."
ref="$(cat agentflow_core/sandbox/sugarbun.ref)"
if [[ ! "${ref}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "agentflow_core/sandbox/sugarbun.ref must hold one 40-character commit SHA" >&2
  exit 1
fi
if [[ -n "${SUGARBUN_SOURCE_DIR:-}" ]]; then
  test -d "${SUGARBUN_SOURCE_DIR}" || { echo "SUGARBUN_SOURCE_DIR=${SUGARBUN_SOURCE_DIR} does not exist" >&2; exit 1; }
  exit 0
fi
dir=.sugarbun-source
if [[ "$(git -C "${dir}" rev-parse HEAD 2>/dev/null || true)" == "${ref}" ]]; then
  exit 0
fi
echo "Fetching SugarBun ${ref} into ${dir}"
rm -rf "${dir}"
git init -q "${dir}"
git -C "${dir}" fetch -q --depth 1 "${SUGARBUN_REPOSITORY:-https://github.com/esconsulting-io/sugarbun.git}" "${ref}"
git -C "${dir}" -c advice.detachedHead=false checkout -q FETCH_HEAD
