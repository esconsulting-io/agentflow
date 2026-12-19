#!/usr/bin/env bash
# Smoke test of a built web container against bare Core: Keycloak sign-in, the agent list, and a chat turn as an admin and as a member
# (smoke.spec.ts), then a clean stop on SIGTERM. .github/workflows/stack-e2e-full.yml runs it; see README.md.
# Usage: web/tests/stack-smoke/run.sh <web image> [passes]
set -euo pipefail
image=$1 passes=${2:-1}
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
export E2E_STATE_DIR="${E2E_STATE_DIR:-$root/tests/stack_e2e/.stack-web}"
export OIDC_PORT="${OIDC_PORT:-8180}" WEB_PORT="${WEB_PORT:-5173}"
export WEB_ORIGIN="http://127.0.0.1:$WEB_PORT" OIDC_ISSUER="http://127.0.0.1:$OIDC_PORT/realms/agentflow"
export COMPOSE_PROJECT_NAME="web-smoke-$WEB_PORT"
container="web-smoke-$WEB_PORT"
keycloak=(docker compose -f "$root/web/tests/oidc/compose.yml")
# The browser image web CI pins: its Playwright must match web/node_modules.
playwright=$(grep -om1 'mcr.microsoft.com/playwright:[^ ]*' "$root/.github/workflows/web-ci.yml")

finish() {
  "${keycloak[@]}" logs --no-color >"$E2E_STATE_DIR/keycloak.log" 2>&1 || true
  docker rm -f "$container" >/dev/null 2>&1 || true
  "${keycloak[@]}" down || true
  "$root/scripts/stack_e2e.sh" down || true
}

run_pass() { # <number>: a fresh container, the browser test, then SIGTERM
  local failed=0 code
  docker run -d --name "$container" --network host --read-only --cap-drop ALL --security-opt no-new-privileges \
    -e HOST=127.0.0.1 -e PORT="$WEB_PORT" -e APP_ORIGIN="$WEB_ORIGIN" -e APP_PREVIEW_MODE=false \
    -e AUTH_PROVIDER=oidc -e OIDC_ISSUER="$OIDC_ISSUER" -e OIDC_CLIENT_ID=agentflow-web -e OIDC_PROVIDER=keycloak \
    -e AGENTFLOW_API_URL="$E2E_CORE_URL" -e AGENTFLOW_ALLOW_INSECURE_UPSTREAM=true "$image" >/dev/null
  if curl -fs --retry 30 --retry-delay 1 --retry-connrefused "$WEB_ORIGIN/healthz" >/dev/null; then
    docker run --rm --init --network host --ipc host --user "$(id -u):$(id -g)" -e HOME=/tmp \
      -e WEB_ORIGIN -e OIDC_ISSUER -e E2E_CORE_URL -e E2E_PROVIDER_URL \
      -v "$root/web:/web:ro" -v "$E2E_STATE_DIR:/state" -w /web "$playwright" \
      node_modules/.bin/playwright test --config playwright.stack-smoke.config.ts --output "/state/browser-$1" || failed=1
  else
    failed=1
  fi
  docker stop -t 15 "$container" >/dev/null
  code=$(docker inspect -f '{{.State.ExitCode}}' "$container")
  if [[ "$code" == 0 ]]; then
    echo "The web container stopped cleanly on SIGTERM"
  else
    echo "The web container exited with $code on SIGTERM (137: it was killed after 15 seconds)" >&2
    failed=1
  fi
  docker logs "$container" >"$E2E_STATE_DIR/web-$1.log" 2>&1
  docker rm "$container" >/dev/null
  return "$failed"
}

if [[ -e "$E2E_STATE_DIR/env" ]]; then
  echo "A stack is already recorded in $E2E_STATE_DIR; stop it first" >&2
  exit 1
fi
mkdir -p "$E2E_STATE_DIR"
trap finish EXIT
"${keycloak[@]}" up -d --wait
E2E_OIDC_ISSUER="$OIDC_ISSUER" "$root/scripts/stack_e2e.sh" up
set -a
# shellcheck disable=SC1091
source "$E2E_STATE_DIR/env"
set +a
passed=0
for pass in $(seq 1 "$passes"); do
  echo "Pass $pass of $passes"
  if run_pass "$pass"; then passed=$((passed + 1)); fi
done
echo "$passed of $passes passes succeeded" | tee "$E2E_STATE_DIR/result"
[[ "$passed" == "$passes" ]]
