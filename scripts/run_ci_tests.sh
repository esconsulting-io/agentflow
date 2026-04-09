#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

PYTHON_BIN="${PYTHON_BIN:-python}"

# Shared CI test command used by both GitHub Actions and local agents.
# Keep this as the single source of truth for blocking CI test selection.
"${PYTHON_BIN}" -m pytest tests/ \
  -m "not real_api and not flaky and not slow and not very_slow" \
  --ignore=tests/api/test_export_mcp.py \
  --ignore=tests/api/test_kb_preview_api.py \
  --ignore=tests/api/test_kb_search_filters_api.py \
  --ignore=tests/knowledge/test_ml_integration.py \
  --ignore=tests/component/ \
  --ignore=tests/integration/test_live_endpoints.py \
  --ignore=tests/e2e/test_kb_create_and_search.py \
  --ignore=tests/integration/test_email_tools.py \
  --cov=framework --cov=app --cov=tools \
  --cov-report=term-missing \
  --cov-fail-under=0 \
  -v --tb=short \
  --timeout=300 \
  "$@"
