#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="${ROOT_DIR}/docker-compose.budget-lab.yml"
# The accounting profile owns a fresh project; never enter the legacy pre-cleanup path.
if [[ "${1:-local}" == "accounting" ]]; then
  SCENARIO="${2:-smoke}"
  case "$SCENARIO" in
    smoke|matrix|ledger|load|kill|rpm|user-cap-eval|fresh-unestimated|funder-lost|withdrawn) ;;
    *) echo "unsupported accounting scenario" >&2; exit 2 ;;
  esac
  [[ $# -le 2 ]] || { echo "accounting accepts only a named scenario" >&2; exit 2; }
  RUN_ID="$(LC_ALL=C od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
  ACCOUNTING_PROJECT="agentflow-accounting-${RUN_ID}"
  EVIDENCE_DIR="${ROOT_DIR}/.local/budget-accounting/${RUN_ID}"
  mkdir -p "$EVIDENCE_DIR"
  ACCOUNTING_COMPOSE=(docker compose -p "$ACCOUNTING_PROJECT" -f "$COMPOSE_FILE")
  ACCOUNTING_IMAGE_READY=false
  accounting_cleanup() {
    status=$?
    trap - EXIT INT TERM
    # Copy only this project's evidence before deleting its own containers/volumes.
    if [[ "$ACCOUNTING_IMAGE_READY" == true ]]; then
      "${ACCOUNTING_COMPOSE[@]}" run --rm --no-deps test \
        tar -C /evidence -cf - . > "$EVIDENCE_DIR/evidence.tar" || status=1
    fi
    "${ACCOUNTING_COMPOSE[@]}" down -v --remove-orphans > "$EVIDENCE_DIR/cleanup.log" 2>&1 || status=1
    exit "$status"
  }
  trap accounting_cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  "${ACCOUNTING_COMPOSE[@]}" build test > "$EVIDENCE_DIR/build.log" 2>&1
  ACCOUNTING_IMAGE_READY=true
  ACCOUNTING_IMAGE="$(docker image inspect -f '{{.Id}}' "${ACCOUNTING_PROJECT}-test")"
  [[ "$(docker image inspect -f '{{.Config.User}}' "$ACCOUNTING_IMAGE")" == "agentflow" ]]
  EVIDENCE_VOLUME="${ACCOUNTING_PROJECT}_budget_lab_evidence"
  if docker volume inspect "$EVIDENCE_VOLUME" >/dev/null 2>&1; then
    echo "refusing an existing accounting evidence volume" >&2
    exit 1
  fi
  docker volume create --label "com.docker.compose.project=$ACCOUNTING_PROJECT" \
    --label com.docker.compose.volume=budget_lab_evidence "$EVIDENCE_VOLUME" > "$EVIDENCE_DIR/volume-init.log"
  # Only this new empty volume is writable to the one-shot root initializer.
  # The lab and every application subprocess retain the image's non-root user.
  docker run --rm --network none --read-only --user 0:0 \
    --mount "type=volume,source=$EVIDENCE_VOLUME,target=/evidence" \
    --entrypoint /bin/sh "$ACCOUNTING_IMAGE" -eu -c '
      [ -z "$(find /evidence -mindepth 1 -maxdepth 1 -print -quit)" ]
      chown "$(id -u agentflow):$(id -g agentflow)" /evidence
    ' >> "$EVIDENCE_DIR/volume-init.log" 2>&1
  PG_ID="$("${ACCOUNTING_COMPOSE[@]}" run --detach --no-deps --use-aliases postgres)"
  REDIS_ID="$("${ACCOUNTING_COMPOSE[@]}" run --detach --no-deps --use-aliases redis)"
  for OWNED_ID in "$PG_ID" "$REDIS_ID"; do
    [[ "$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.project" }}' "$OWNED_ID")" == "$ACCOUNTING_PROJECT" ]]
    [[ "$(docker inspect -f '{{.State.Running}}' "$OWNED_ID")" == "true" ]]
    [[ "$(docker inspect -f '{{json .HostConfig.PortBindings}}' "$OWNED_ID")" == "{}" ]]
  done
  [[ "$(docker network inspect -f '{{.Internal}}' "${ACCOUNTING_PROJECT}_budget-lab")" == "true" ]]
  for attempt in $(seq 1 60); do
    if docker exec "$PG_ID" pg_isready -U postgres -d budget_lab >/dev/null 2>&1 && \
       docker exec "$REDIS_ID" redis-cli ping | grep -qx PONG; then break; fi
    [[ "$attempt" != 60 ]] || { echo "owned accounting storage did not become ready" >&2; exit 1; }
    sleep 1
  done
  printf '%s\n' "$ACCOUNTING_PROJECT" "$PG_ID" "$REDIS_ID" > "$EVIDENCE_DIR/owned-resources.txt"
  "${ACCOUNTING_COMPOSE[@]}" run --rm --no-deps \
    -e BUDGET_ACCOUNTING_INTERNAL_NETWORK=true \
    -e DATABASE_URL=postgresql+asyncpg://postgres:postgres@postgres:5432/postgres \
    -e DB_PGBOUNCER_MODE=false -e PYTHON_DOTENV_DISABLED=1 \
    -e LITELLM_LOCAL_MODEL_COST_MAP=True -e AWS_EC2_METADATA_DISABLED=true \
    -e AWS_CONFIG_FILE=/dev/null -e AWS_SHARED_CREDENTIALS_FILE=/dev/null \
    -e DD_TRACE_ENABLED=false -e AGENTFLOW_EXTENSION_MODULES= \
    test /opt/venv/bin/python -m scripts.manual.budget_load.lab "$SCENARIO" \
    > "$EVIDENCE_DIR/accounting.log" 2>&1
  exit 0
fi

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
    tests/integration/test_outbox_llm_usage.py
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
