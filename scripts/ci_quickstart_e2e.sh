#!/usr/bin/env bash
# README quick start, end to end, on a machine with no AWS credentials: copy .env.sample, fill the minimal block,
# `make db-migrate-docker`, `make dev-db`, wait for /ready, then the "First chat" requests. The platform key source
# comes only from .env.sample and the Compose defaults (environment), and Anthropic is the single provider key, so
# this proves a laptop without AWS gets a chat, not a 503, and that the other providers count as absent.
#
# The only model provider is benchmarks/load/stub_provider.py (Anthropic wire format), run inside the dev container:
# no provider key or budget is spent. Run from the repository root on a disposable machine (CI): it writes .env and
# starts the dev Compose stack.
set -euo pipefail

BASE=http://localhost:8001
DEV_CONTAINER=${QUICKSTART_CONTAINER:-agentflow-dev}
STUB_PORT=18200
LOG_DIR=${QUICKSTART_LOG_DIR:-test-reports/quickstart}
mkdir -p "$LOG_DIR"

test ! -e .env || { echo ".env exists; run on a clean checkout"; exit 1; }
cp .env.sample .env
cat >>.env <<ENV

# --- quickstart e2e: the README's minimal local setup ---
ANTHROPIC_API_KEY=stub
ANTHROPIC_API_BASE=http://127.0.0.1:${STUB_PORT}
DATABASE_URL=postgresql://postgres:postgres@postgres:5432/agentflow
LOCAL_DEVELOPMENT=true
DEV_AUTH_BYPASS=true
DEV_TENANT_NAME=agentflow
TENANT=agentflow
PREWARM_TENANTS=agentflow
TENANT_NAMES=agentflow
ENV
for name in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_PROFILE; do
  test -z "${!name:-}" || { echo "$name is set; this check needs a machine without AWS credentials"; exit 1; }
done
# The key source must come from the sample, not from this runner.
test -z "${PLATFORM_LLM_API_KEY_SOURCE:-}" || { echo "PLATFORM_LLM_API_KEY_SOURCE is set in the runner"; exit 1; }
grep -qx 'PLATFORM_LLM_API_KEY_SOURCE=environment' .env || { echo ".env.sample no longer selects environment"; exit 1; }

dump_logs() {
  df -h / || true
  docker compose --profile development --profile database logs --no-color >"$LOG_DIR/compose.log" 2>&1 || true
  docker exec "$DEV_CONTAINER" cat /tmp/stub.log >"$LOG_DIR/stub.log" 2>/dev/null || true
}
trap dump_logs EXIT

# Hosted pull requests build the development image while the first README command builds and runs the production one.
# `make dev-db` then finds the image it would have built. Everywhere else, pushes to main included, the two README
# commands do all the work themselves.
early_build=""
if [[ "${QUICKSTART_EARLY_DEV_BUILD:-}" == true ]]; then
  make sugarbun-source
  docker compose --profile development build agentflow-dev >"$LOG_DIR/dev-image-build.log" 2>&1 &
  early_build=$!
fi
make db-migrate-docker
if [[ -n "$early_build" ]]; then
  wait "$early_build" || echo "The early build failed (dev-image-build.log); make dev-db builds the image itself."
fi
make dev-db
if [[ -n "${QUICKSTART_CONTAINER:-}" ]]; then
  address=$(docker compose --profile development port agentflow-dev 8000)
  BASE="http://$address"
fi

ready=""
for _ in $(seq 1 90); do
  if curl -sf -o /dev/null "$BASE/ready"; then ready=1; break; fi
  sleep 2
done
test -n "$ready" || { echo "/ready never returned 200"; curl -s "$BASE/ready" || true; exit 1; }

docker exec -d "$DEV_CONTAINER" sh -c "python benchmarks/load/stub_provider.py --port ${STUB_PORT} >/tmp/stub.log 2>&1"
stub_up=""
for _ in $(seq 1 30); do
  if docker exec "$DEV_CONTAINER" python -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${STUB_PORT}/v1/models')" >/dev/null 2>&1; then
    stub_up=1; break
  fi
  sleep 1
done
test -n "$stub_up" || { echo "stub provider did not start"; exit 1; }

AGENT_ID=$(curl -sf "$BASE/api/v1/agents" | jq -r '.[] | select(.name == "MainAgent") | .id')
test -n "$AGENT_ID" || { echo "MainAgent not listed"; exit 1; }

curl -sS -N --max-time 120 -X POST "$BASE/api/v1/agents/$AGENT_ID/chat" \
  -H 'Content-Type: application/json' \
  -d '{"message": "Say hello in five words.", "message_id": "quickstart-e2e-1"}' \
  -w '\n%{http_code}\n' >"$LOG_DIR/first-chat.sse"

python3 - "$LOG_DIR/first-chat.sse" <<'PY'
import json
import sys

lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
status = lines[-1].strip()
events = [json.loads(line[5:]) for line in lines if line.startswith("data:")]
types = [event.get("type") for event in events]
print(f"HTTP {status}; event types: {types}")
assert status == "200", f"first chat returned HTTP {status}: {lines[:20]}"
ends = [event for event in events if event.get("type") == "end"]
assert ends, "no end event"
content = ends[-1]["content"]
assert content.get("success") is True, f"turn did not succeed: {content}"
assert "pong" in (content.get("result") or ""), f"answer did not come from the stub provider: {content}"
print("First chat OK:", content.get("models_used"))
PY
