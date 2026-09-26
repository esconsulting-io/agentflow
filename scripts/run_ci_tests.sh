#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

CI_TEST_SHARD="${CI_TEST_SHARD:-all}"

if [[ "${CI_TEST_SHARD}" == "all" || "${CI_TEST_SHARD}" == "serial" ]]; then
  missing_prerequisites=()
  [[ -n "${DATABASE_URL:-}" ]] || missing_prerequisites+=(DATABASE_URL)
  [[ -n "${TENANT:-}" ]] || missing_prerequisites+=(TENANT)
  [[ -n "${REDIS_URL:-}" ]] || missing_prerequisites+=(REDIS_URL)
  [[ -n "${BUDGET_TEST_DATABASE_URL:-}" ]] || missing_prerequisites+=(BUDGET_TEST_DATABASE_URL)
  [[ -n "${BUDGET_TEST_REDIS_URL:-}" ]] || missing_prerequisites+=(BUDGET_TEST_REDIS_URL)
  if (( ${#missing_prerequisites[@]} > 0 )); then
    echo "Blocking CI shard '${CI_TEST_SHARD}' requires PostgreSQL tenant and Redis services." >&2
    echo "Missing: ${missing_prerequisites[*]}. Start the local services and export a disposable tenant identity." >&2
    exit 2
  fi
fi

if [ -n "${PYTHON_BIN:-}" ]; then
  PYTHON_CMD=("${PYTHON_BIN}")
elif command -v uv >/dev/null 2>&1; then
  PYTHON_CMD=(uv run --locked python)
elif [ -n "${VIRTUAL_ENV:-}" ] && command -v python >/dev/null 2>&1; then
  PYTHON_CMD=(python)
elif [ -x "${ROOT_DIR}/.venv/bin/python" ]; then
  PYTHON_CMD=("${ROOT_DIR}/.venv/bin/python")
elif [ -x "${ROOT_DIR}/venv/bin/python" ]; then
  PYTHON_CMD=("${ROOT_DIR}/venv/bin/python")
else
  PYTHON_CMD=(python)
fi

# If the selected interpreter cannot import pytest, fall back to whichever
# `python` is on PATH (common when .venv exists but is stale/incomplete).
if ! "${PYTHON_CMD[@]}" -c "import pytest" >/dev/null 2>&1; then
  if command -v python >/dev/null 2>&1 && python -c "import pytest" >/dev/null 2>&1; then
    PYTHON_CMD=(python)
  fi
fi
CI_TEST_MARK_EXPRESSION="${CI_TEST_MARK_EXPRESSION:-not real_api and not flaky and not slow and not very_slow and not live and not performance}"
CI_UNIT_SHARD_INDEX="${CI_UNIT_SHARD_INDEX:-0}"
CI_UNIT_SHARD_TOTAL="${CI_UNIT_SHARD_TOTAL:-2}"
CI_FAIL_ON_SKIP="${CI_FAIL_ON_SKIP:-1}"
AWS_EC2_METADATA_DISABLED="${AWS_EC2_METADATA_DISABLED:-true}"
CI_REPORT_DIR="${CI_REPORT_DIR:-test-reports}"

export AWS_EC2_METADATA_DISABLED CI_FAIL_ON_SKIP CI_TEST_SHARD CI_UNIT_SHARD_INDEX CI_UNIT_SHARD_TOTAL
mkdir -p "${CI_REPORT_DIR}"

# Shared CI test command used by both GitHub Actions and local agents.
# Keep this as the single source of truth for blocking CI test selection.
# First enforce skip policy so new unconditional skips cannot silently enter CI.
"${PYTHON_CMD[@]}" scripts/check_unconditional_test_skips.py

"${PYTHON_CMD[@]}" -m pytest tests/ \
  -o "addopts=--strict-markers" \
  -m "${CI_TEST_MARK_EXPRESSION}" \
  -p scripts.ci_test_sharding \
  --junitxml="${CI_REPORT_DIR}/pytest-junit.xml" \
  -v --tb=short \
  --timeout=300 \
  "$@"
