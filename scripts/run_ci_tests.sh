#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

if [ -z "${PYTHON_BIN:-}" ]; then
  # Prefer the currently active virtual environment (e.g., uv run) if available.
  if [ -n "${VIRTUAL_ENV:-}" ] && command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
  elif [ -x "${ROOT_DIR}/.venv/bin/python" ]; then
    PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
  elif [ -x "${ROOT_DIR}/venv/bin/python" ]; then
    PYTHON_BIN="${ROOT_DIR}/venv/bin/python"
  else
    PYTHON_BIN="python"
  fi
fi

# If the selected interpreter cannot import pytest, fall back to whichever
# `python` is on PATH (common when .venv exists but is stale/incomplete).
if ! "${PYTHON_BIN}" -c "import pytest" >/dev/null 2>&1; then
  if command -v python >/dev/null 2>&1 && python -c "import pytest" >/dev/null 2>&1; then
    PYTHON_BIN="python"
  fi
fi
CI_TEST_MARK_EXPRESSION="${CI_TEST_MARK_EXPRESSION:-not real_api and not flaky and not slow and not very_slow and not live and not component}"
AWS_EC2_METADATA_DISABLED="${AWS_EC2_METADATA_DISABLED:-true}"
CI_REPORT_DIR="${CI_REPORT_DIR:-test-reports}"

export AWS_EC2_METADATA_DISABLED
mkdir -p "${CI_REPORT_DIR}"

# Shared CI test command used by both GitHub Actions and local agents.
# Keep this as the single source of truth for blocking CI test selection.
# First enforce skip policy so new unconditional skips cannot silently enter CI.
"${PYTHON_BIN}" scripts/check_unconditional_test_skips.py

"${PYTHON_BIN}" -m pytest tests/ \
  -m "${CI_TEST_MARK_EXPRESSION}" \
  --cov=framework --cov=app --cov=tools \
  --cov-report=term-missing \
  --cov-report=xml:"${CI_REPORT_DIR}/coverage.xml" \
  --junitxml="${CI_REPORT_DIR}/pytest-junit.xml" \
  --cov-fail-under=0 \
  -v --tb=short \
  --timeout=300 \
  "$@"
