#!/usr/bin/env bash
set -euo pipefail

profile="${1:-quick}"

run() {
  printf '\n==> %s\n' "$*"
  "$@"
}

case "$profile" in
  preflight)
    run make preflight
    ;;
  quick)
    run uv run ruff check .
    run uv run ruff format --check .
    run uv run pyright
    run uv run python -m pytest tests/unit -m "not real_api and not live" --no-cov
    ;;
  full)
    run uv lock --check
    run uv run ruff check .
    run uv run ruff format --check .
    run uv run pyright
    run uv run python -m scripts.alembic_cli heads
    run uv run bash scripts/run_ci_tests.sh
    ;;
  lint)
    run uv run ruff check .
    run uv run ruff format --check .
    ;;
  unit)
    run uv run python -m pytest tests/unit -m "not real_api and not live" --no-cov
    ;;
  ci)
    run uv run bash scripts/run_ci_tests.sh
    ;;
  *)
    cat >&2 <<'USAGE'
Usage: bash .agents/skills/agentflow-code-change-verification/scripts/run.sh [quick|preflight|full|lint|unit|ci]
USAGE
    exit 2
    ;;
esac
