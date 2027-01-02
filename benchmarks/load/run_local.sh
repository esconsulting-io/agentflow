#!/usr/bin/env bash
# Bring up a disposable AgentFlow for the load profiles, run them, and remove everything it started.
#
#   benchmarks/load/run_local.sh                        # all three profiles
#   PROFILES="read_path" benchmarks/load/run_local.sh --enforce-budget
#
# Extra arguments are passed to every `run.py run` call. Needs docker and uv, and k6 unless --serial-only.
#
# Isolation: every variable the application can resolve a database, cache or model provider from
# is pinned below, so nothing inherited from the shell or a developer's .env is used, and
# benchmarks/load/destination.py proves where the database connections land before anything is
# migrated or seeded. The only model provider configured is the stand-in.
#
# Left behind on purpose: result files and this run's logs under tests/results/load.
# Removed on exit, including after a failure or Ctrl-C: the containers with their volumes, the
# stand-in provider and the AgentFlow process.
#
# Environment knobs, all optional:
#   PROFILES             space-separated profiles to run (default: chat read_path write_path)
#   LOAD_PG_PORT, LOAD_REDIS_PORT, LOAD_API_PORT, LOAD_STUB_PORT, LOAD_STATSD_PORT
#   LOAD_TENANT          tenant and database name (default: loadtest)
#   LOAD_CHAT_RATE       chat turns per second under load (default: run.py's, 2)
#   LOAD_CHAT_DURATION   length of the chat load phase (default: run.py's, 60s)
#   LOAD_CHAT_STAGES     chat arrival-rate stages instead of a fixed rate, as run.py --stages takes them
#   LOAD_SELF_CHECK      set to 1 to also run benchmarks/load/self_check.py against the running stack
#   AGENTFLOW_LOAD_OVERLAY   directory with a fork's own routes, cycles, limits and budgets
set -euo pipefail

cd "$(dirname "$0")/../.."

# The order only matters for the checkout counts: the usage and trace routes borrow more
# connections once chat turns exist, and the budgets were recorded in this order.
PROFILES="${PROFILES:-chat read_path write_path}"
PG_PORT="${LOAD_PG_PORT:-55610}"
REDIS_PORT="${LOAD_REDIS_PORT:-56610}"
API_PORT="${LOAD_API_PORT:-8021}"
STUB_PORT="${LOAD_STUB_PORT:-18200}"
STATSD_PORT="${LOAD_STATSD_PORT:-18125}"
TENANT_NAME="${LOAD_TENANT:-loadtest}"
RUN_ID="$(date -u +%Y%m%dt%H%M%Sz)-$(printf '%04x' "$RANDOM")"
PG_CONTAINER="agentflow-load-pg-${RUN_ID}"
REDIS_CONTAINER="agentflow-load-redis-${RUN_ID}"
RESULTS_DIR="tests/results/load"
LOG_DIR="${RESULTS_DIR}/logs/${RUN_ID}"
BASE_URL="http://127.0.0.1:${API_PORT}"
mkdir -p "$LOG_DIR"

stop_tree() {
  local pid="$1"
  [[ -n "$pid" ]] || return 0
  # `uv run` keeps the real process as a child.
  pkill -TERM -P "$pid" 2>/dev/null || true
  kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.5
  done
  pkill -KILL -P "$pid" 2>/dev/null || true
  kill -KILL "$pid" 2>/dev/null || true
}

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  stop_tree "${REPORTING_PID:-}"
  stop_tree "${API_PID:-}"
  stop_tree "${STUB_PID:-}"
  # -v removes the anonymous data volumes with the containers.
  docker rm -f -v "$PG_CONTAINER" "$REDIS_CONTAINER" >/dev/null 2>&1 || true
  echo "Run ${RUN_ID}: containers, volumes and processes removed; logs kept in ${LOG_DIR}"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker run -d --name "$PG_CONTAINER" --label "agentflow-load-run=${RUN_ID}" \
  -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB="$TENANT_NAME" \
  -p "127.0.0.1:${PG_PORT}:5432" pgvector/pgvector:pg16 \
  -c shared_preload_libraries=pg_stat_statements -c max_connections=200 >/dev/null
docker run -d --name "$REDIS_CONTAINER" --label "agentflow-load-run=${RUN_ID}" \
  -p "127.0.0.1:${REDIS_PORT}:6379" redis:7-alpine >/dev/null
# Over TCP: the image's first-start setup server only listens on a socket and is then restarted.
until docker exec "$PG_CONTAINER" psql -h 127.0.0.1 -U postgres -d "$TENANT_NAME" -Atc "SELECT 1" >/dev/null 2>&1; do
  sleep 1
done
# Set from inside the container this run started, so the destination check can recognise it.
docker exec "$PG_CONTAINER" psql -h 127.0.0.1 -U postgres -d "$TENANT_NAME" -q \
  -c "ALTER DATABASE \"${TENANT_NAME}\" SET agentflow_load.run = '${RUN_ID}'"

# Explicit values win over anything in a developer's .env. Tenant connections, migrations and
# provisioning each prefer AURORA_* or POSTGRES_* over DATABASE_URL, so all three are pinned.
export ENVIRONMENT=local
export TENANT="$TENANT_NAME" TENANT_NAMES="$TENANT_NAME" TENANT_DATABASES="$TENANT_NAME" DEV_TENANT_NAME="$TENANT_NAME"
# The dev-auth bypass is a local-development feature; config/settings.py refuses it unless
# LOCAL_DEVELOPMENT is also on.
export LOCAL_DEVELOPMENT=true DEV_AUTH_BYPASS=true
# Measure the opt-in read routes on the disposable tenant with the same actor that seeds them.
export DECISION_INBOX_ENABLED=true
# Platform provider keys come from this environment (the stub), never AWS Secrets Manager.
export PLATFORM_LLM_API_KEY_SOURCE=environment
export WORKER_MODE=web
export DATABASE_URL="postgresql://postgres:postgres@localhost:${PG_PORT}/${TENANT_NAME}"
export AURORA_ENDPOINT=localhost AURORA_PORT="$PG_PORT" AURORA_USERNAME=postgres AURORA_PASSWORD=postgres
export POSTGRES_HOST=localhost POSTGRES_PORT="$PG_PORT" POSTGRES_USER=postgres POSTGRES_PASSWORD=postgres
export POSTGRES_ADMIN_DB=postgres
export REDIS_URL="redis://localhost:${REDIS_PORT}/0"
export DB_TENANT_REGISTRY_ENABLED=true
export DD_TRACE_ENABLED=true DD_AGENT_HOST=127.0.0.1 DD_DOGSTATSD_PORT="$STATSD_PORT"
# The only reachable model is the stand-in, and no cloud credentials are available to the server.
export ANTHROPIC_API_KEY=stub ANTHROPIC_API_BASE="http://127.0.0.1:${STUB_PORT}"
export OPENAI_API_KEY= XAI_API_KEY= GEMINI_API_KEY= GOOGLE_API_KEY= OPENROUTER_API_KEY= COHERE_API_KEY=
export AWS_ACCESS_KEY_ID= AWS_SECRET_ACCESS_KEY= AWS_SESSION_TOKEN= AWS_EC2_METADATA_DISABLED=true
# An empty AWS_PROFILE names the profile "", which boto3 rejects (ProfileNotFound) during tenant bootstrap.
unset AWS_PROFILE AWS_DEFAULT_PROFILE

uv run python benchmarks/load/destination.py --tenant "$TENANT_NAME" --port "$PG_PORT" --marker "$RUN_ID"

uv run python scripts/db_migrate.py >"$LOG_DIR/migrate.log" 2>&1 || { tail -40 "$LOG_DIR/migrate.log"; exit 1; }

uv run python benchmarks/load/stub_provider.py --port "$STUB_PORT" >"$LOG_DIR/stub.log" 2>&1 &
STUB_PID=$!
# The reporting key is for run.py only; the server under test must not see it.
env -u DD_API_KEY -u DD_APP_KEY uv run python -m uvicorn main:app --host 127.0.0.1 --port "$API_PORT" --workers 1 \
  >"$LOG_DIR/server.log" 2>&1 &
API_PID=$!
for _ in $(seq 1 120); do
  curl -sf -o /dev/null "$BASE_URL/health" && break
  kill -0 "$API_PID" 2>/dev/null || { tail -40 "$LOG_DIR/server.log"; exit 1; }
  sleep 2
done
curl -sf -o /dev/null "$BASE_URL/health" || { echo "AgentFlow did not become healthy"; tail -40 "$LOG_DIR/server.log"; exit 1; }

DATASET="${RESULTS_DIR}/datasets/${RUN_ID}.json"
seed_args=(--base-url "$BASE_URL" --manifest "$DATASET")
for arg in "$@"; do
  if [[ "$arg" == --serial-only ]]; then
    # Fill the default 50-conversation page and leave a next page. Only the load phase
    # needs the larger dataset. Keep the same three real turns in each conversation.
    seed_args+=(--conversations 51)
    break
  fi
done
uv run python benchmarks/load/seed.py "${seed_args[@]}" >"$LOG_DIR/seed.log" 2>&1 ||
  { tail -40 "$LOG_DIR/seed.log"; exit 1; }
tail -1 "$LOG_DIR/seed.log"

# Reporting reads require published closed-hour coverage. Initialize it before sampling,
# then keep the reporting-only worker running when a profile crosses a UTC hour boundary.
uv run python scripts/backfill_usage_summary.py --tenant "$TENANT_NAME" >"$LOG_DIR/reporting-backfill.log" 2>&1 ||
  { tail -40 "$LOG_DIR/reporting-backfill.log"; exit 1; }
# Only the API emits the per-request checkout metrics sampled by run.py.
env -u DD_API_KEY -u DD_APP_KEY DD_TRACE_ENABLED=false \
  uv run python scripts/run_reporting_worker.py --tenant "$TENANT_NAME" \
  >"$LOG_DIR/reporting-worker.log" 2>&1 &
REPORTING_PID=$!

status=0
run_phase() {
  local phase="$1" result
  shift
  uv run python -X faulthandler "$@" || {
    result=$?
    echo "Load phase $phase exited with status $result" >&2
    # Continue collecting ordinary violations, but preserve a fatal signal and its traceback.
    if (( result >= 128 )); then exit "$result"; fi
    status=$result
  }
}

for profile in $PROFILES; do
  kill -0 "$REPORTING_PID" 2>/dev/null || { tail -40 "$LOG_DIR/reporting-worker.log"; exit 1; }
  # Sizes the chat load phase to the host. The per-turn counts come from the serial phase and do
  # not depend on it. Given before "$@", so an explicit --rate or --duration still wins.
  sizing=()
  if [[ "$profile" == chat ]]; then
    [[ -z "${LOAD_CHAT_RATE:-}" ]] || sizing+=(--rate "$LOAD_CHAT_RATE")
    [[ -z "${LOAD_CHAT_DURATION:-}" ]] || sizing+=(--duration "$LOAD_CHAT_DURATION")
    [[ -z "${LOAD_CHAT_STAGES:-}" ]] || sizing+=(--stages "$LOAD_CHAT_STAGES")
  fi
  run_phase "$profile" benchmarks/load/run.py run --profile "$profile" --base-url "$BASE_URL" \
    --statsd-port "$STATSD_PORT" --run-id "$RUN_ID" --dataset "$DATASET" ${sizing[@]+"${sizing[@]}"} "$@"
done

if [[ "${LOAD_SELF_CHECK:-}" == "1" ]]; then
  run_phase self_check benchmarks/load/self_check.py --base-url "$BASE_URL" --database-url "$DATABASE_URL"
fi
exit "$status"
