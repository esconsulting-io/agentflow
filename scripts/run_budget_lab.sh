#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="${ROOT_DIR}/docker-compose.budget-lab.yml"
PROJECT_NAME="agentflow-budget-lab"
PROFILE="${1:-local}"
PHASE="${2:-all}"

if [[ "${PROFILE}" != "local" && "${PROFILE}" != "integration" && "${PROFILE}" != "release" ]]; then
  echo "usage: $0 [local|integration|release] [all|burst|steady]" >&2
  exit 2
fi
if [[ "${PHASE}" != "all" && "${PHASE}" != "burst" && "${PHASE}" != "steady" ]]; then
  echo "usage: $0 [local|release] [all|burst|steady]" >&2
  exit 2
fi
if [[ "${PROFILE}" != "release" && "${PHASE}" != "all" ]]; then
  echo "${PROFILE} profile only supports phase all" >&2
  exit 2
fi

cleanup() {
  docker compose -p "${PROJECT_NAME}" -f "${COMPOSE_FILE}" down -v --remove-orphans
}

trap cleanup EXIT INT TERM
cleanup

COMPOSE=(docker compose -p "${PROJECT_NAME}" -f "${COMPOSE_FILE}")

"${COMPOSE[@]}" up --build --detach --wait postgres pgbouncer redis fake-provider
"${COMPOSE[@]}" run --rm migrate
if [[ "${PROFILE}" == "integration" ]]; then
  "${COMPOSE[@]}" run --rm --no-deps test \
    /opt/venv/bin/pytest -q \
    tests/integration/test_budget_admission_coordinator_postgres_redis.py \
    tests/integration/test_budget_attempt_manager_postgres_redis.py \
    tests/integration/test_budget_grant_repository_postgres.py \
    tests/integration/test_budget_operation_lifecycle_postgres_redis.py \
    tests/integration/test_budget_policy_store_postgres.py \
    tests/integration/test_budget_redis_escrow_real_redis.py \
    tests/integration/test_budget_reporting_postgres.py \
    tests/integration/test_runtime_session_generations_postgres.py \
    tests/integration/test_scoped_budget_override_postgres.py \
    tests/integration/test_outbox_llm_usage.py \
    tests/integration/test_budget_schema_activation_postgres.py
elif [[ "${PROFILE}" == "release" ]]; then
  if [[ "${PHASE}" == "all" || "${PHASE}" == "burst" ]]; then
    BUDGET_SCALE_PROFILE=release BUDGET_SCALE_PHASE=burst \
      "${COMPOSE[@]}" run --rm --no-deps test
  fi
  if [[ "${PHASE}" == "all" || "${PHASE}" == "steady" ]]; then
    BUDGET_SCALE_PROFILE=release BUDGET_SCALE_PHASE=steady \
      "${COMPOSE[@]}" run --rm --no-deps test
  fi
else
  BUDGET_SCALE_PROFILE=local BUDGET_SCALE_PHASE=local \
    "${COMPOSE[@]}" run --rm --no-deps test
fi
