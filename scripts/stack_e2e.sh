#!/usr/bin/env bash
# Disposable local AgentFlow stack for the per-PR stack E2E suite (tests/stack_e2e).
#
#   scripts/stack_e2e.sh up     # start everything, write tests/stack_e2e/.stack/env
#   scripts/stack_e2e.sh down   # stop everything and drop the tenant database
#   scripts/stack_e2e.sh test [tests/stack_e2e/test_x.py ...] [pytest args]
#                               # up, run the suite (or those files), always down
#
# Starts, on free loopback ports: a fresh tenant database (migrated and
# catalog-synced) on an existing PostgreSQL server, the scripted provider
# (tests/stack_e2e/fake_llm_provider.py), and this checkout's API
# (WORKER_MODE=web) and worker (WORKER_MODE=worker) as separate processes.
# No paid provider, Auth0 or remote service is called.
#
# Requires `uv sync --locked` and running PostgreSQL (pgvector) and Redis.
# E2E_POSTGRES_URL is the server's admin URL without a database (default
# postgresql://agentflow:agentflow@127.0.0.1:5432); E2E_REDIS_URL defaults to
# redis://127.0.0.1:6379/0. E2E_BOOT_TIMEOUT bounds the whole boot (seconds).
# Tenant object storage (KB and attachment uploads): the stack starts its own
# LocalStack S3 container with docker, or uses E2E_S3_ENDPOINT_URL when set.
# The KB website crawler only fetches globally routable addresses, so on Linux
# with passwordless sudo the stack aliases E2E_PUBLIC_SITE_HOST (default
# 11.22.33.44) onto loopback for the crawl test's local site; elsewhere set
# E2E_PUBLIC_SITE_HOST to an address you have bound yourself.
# MCP endpoints and OAuth issuers must be public HTTPS hosts, so the API and
# worker send HTTPS through tests/stack_e2e/fake_internet.py: a loopback CONNECT
# proxy that serves example.net from a local TLS server signed by a per-run CA
# and tunnels every other host untouched, except api.openai.com and
# api.anthropic.com, whose hardcoded model-discovery calls it forwards to the
# scripted provider so fake keys never reach a real provider. Customer toolkit
# and custom tool tests need the sugarbun package installed in the app environment.
# E2E_APP_DIR runs the API and worker from another checkout (after its own
# `uv sync --locked`) while this checkout keeps the harness, fake provider and
# tests: Bugspray dispatch tests a candidate SHA with the suite from main.
# E2E_LIVE_OPENAI_API_KEY switches the stack to real models (the nightly
# real-provider lane, tests/stack_e2e/test_live.py): the API and worker call
# api.openai.com with that key, through the fake internet's untouched tunnel,
# and get no Anthropic key, so every default resolves to an OpenAI model. The
# scripted provider still starts (fixtures reach it) but nothing is routed to it.
# E2E_OIDC_ISSUER boots Core bare instead, the way an installation with its own identity provider runs it: no dev
# sign-in bypass and no extension, and users sign in with tokens from that issuer (web/tests/oidc). pytest's suite needs
# the bypass, so only the web app's smoke test (web/tests/stack-smoke) uses this mode.
# E2E_NORTHWIND=true adds a separate API with the Northwind fixture in this mode.
# E2E_APP_PYTHON instead runs migrations, the catalog sync, the API and the
# worker from an installed wheel: that interpreter's venv (`uv pip install -r
# core-requirements.txt agentflow_backend-*.whl`), isolated (-I) and outside any
# checkout, the way a deployment runs it. The release gate uses this mode.
set -euo pipefail

HARNESS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CORE_DIR="$(cd "${E2E_APP_DIR:-$HARNESS_DIR}" && pwd)"
SUITE_DIR="$HARNESS_DIR/tests/stack_e2e"
# E2E_STATE_DIR gives one of several stacks on the same host its own state (scripts/run_stack_suites.sh).
STATE_DIR="${E2E_STATE_DIR:-$SUITE_DIR/.stack}"
POSTGRES_URL="${E2E_POSTGRES_URL:-postgresql://agentflow:agentflow@127.0.0.1:5432}"
REDIS_URL="${E2E_REDIS_URL:-redis://127.0.0.1:6379/0}"
APP_PYTHON="${E2E_APP_PYTHON:-}"
OIDC_ISSUER="${E2E_OIDC_ISSUER:-}"
LIVE_OPENAI_KEY="${E2E_LIVE_OPENAI_API_KEY:-}"
BOOT_TIMEOUT="${E2E_BOOT_TIMEOUT:-300}"
S3_ENDPOINT_URL="${E2E_S3_ENDPOINT_URL:-}"
LOCALSTACK_IMAGE="${E2E_LOCALSTACK_IMAGE:-localstack/localstack:4.14.0}"
PUBLIC_SITE_HOST="${E2E_PUBLIC_SITE_HOST:-}"

core_python() { # runs python in the harness environment; stdin is the script
  (cd "$HARNESS_DIR" && uv run --no-sync python - "$@")
}

# The servers' ports stay bound from before they are written down until each server takes over its socket, so nothing
# else on the host can claim one during the boot: scripts/reserve_ports.py binds them and re-runs this script.
RESERVED=(E2E_PROVIDER E2E_API E2E_WORKER E2E_INTERNET)
if [[ -n "$OIDC_ISSUER" && "${E2E_NORTHWIND:-}" == true ]]; then
  RESERVED+=(E2E_NORTHWIND_API)
fi
if [[ "${1:-}" =~ ^(up|test)$ && "${E2E_PORTS_RESERVED_BY:-}" != "$$" ]]; then
  export E2E_PORTS_RESERVED_BY=$$ # exec keeps the pid; a nested run has its own and reserves its own ports
  exec python3 -I "$HARNESS_DIR/scripts/reserve_ports.py" "${RESERVED[@]}" -- \
    bash "$HARNESS_DIR/scripts/stack_e2e.sh" "$@"
fi

release_ports() { # [NAME to keep]: close this shell's copy of the other reserved sockets
  local name fd
  for name in "${RESERVED[@]}"; do
    fd="${name}_FD"
    [[ "$name" == "${1:-}" ]] || eval "exec ${!fd}>&-"
  done
}

boot_deadline=0
wait_for() { # <description> <process name|-> <command...>: poll once a second until the boot deadline
  local description=$1 process=$2
  shift 2
  until "$@" >/dev/null 2>&1; do
    if [[ "$process" != - ]] && ! kill -0 "$(cat "$STATE_DIR/$process.pid")" 2>/dev/null; then
      echo "The $process process exited during boot; see $STATE_DIR/$process.log" >&2
      tail -n 40 "$STATE_DIR/$process.log" >&2 || true
      return 1
    fi
    if ((SECONDS >= boot_deadline)); then
      echo "Timed out after ${BOOT_TIMEOUT}s of boot waiting for $description; logs are in $STATE_DIR" >&2
      return 1
    fi
    sleep 1
  done
  echo "[stack-e2e] $description after ${SECONDS}s"
}

database_admin() { # create|drop <database>
  core_python "$POSTGRES_URL" "$1" "$2" <<'PY'
import asyncio, sys
import asyncpg

async def main(url: str, action: str, name: str) -> None:
    conn = await asyncpg.connect(f"{url}/postgres")
    try:
        if action == "create":
            await conn.execute(f'CREATE DATABASE "{name}"')
        else:
            await conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1", name)
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    finally:
        await conn.close()

asyncio.run(main(*sys.argv[1:]))
PY
}

s3_published() {
  docker port "$E2E_TENANT-s3" 4566/tcp | grep -q :
}

s3_available() {
  curl -fsS "$S3_ENDPOINT_URL/_localstack/health" | grep -Eq '"s3": *"(available|running)"'
}

enrollment_due_now() {
  # Bootstrap seeds funder_hourly_reconciliation at the next minute boundary, so a fresh worker would idle up to a
  # minute before enrolling the tenant budget funder. Make that occurrence due now: the worker's funder lane claims it
  # on its first poll. Only the first occurrence moves; the job's schedule is untouched.
  core_python "$POSTGRES_URL/$E2E_TENANT" <<'PY'
import asyncio, sys
import asyncpg

async def main(url: str) -> None:
    conn = await asyncpg.connect(url)
    try:
        moved = await conn.execute(
            "UPDATE scheduled_jobs SET next_run_at = now() WHERE job_type = 'funder_hourly_reconciliation' AND active"
        )
    finally:
        await conn.close()
    if moved != "UPDATE 1":
        # Only a speed-up: the worker still enrolls on the job's own schedule, which the boot waits for.
        print(f"[stack-e2e] warning: no single active funder_hourly_reconciliation job to make due ({moved})")

asyncio.run(main(sys.argv[1]))
PY
}

worker_enrolled() {
  # The worker's funder reconciliation lane enrolls the tenant budget funder;
  # until then chat is refused by fail-closed budget enforcement.
  core_python "$POSTGRES_URL/$E2E_TENANT" <<'PY'
import asyncio, sys
import asyncpg

async def main(url: str) -> None:
    conn = await asyncpg.connect(url)
    try:
        active = await conn.fetchval("SELECT count(*) FROM funder_authorities WHERE status = 'active'")
    finally:
        await conn.close()
    sys.exit(0 if active else 1)

asyncio.run(main(sys.argv[1]))
PY
}

start() { # <name> <reserved port NAME|-> <command...>: background process with its log and pid in STATE_DIR
  local name=$1 port=$2
  shift 2
  # Only the server keeps its socket; a copy elsewhere would leave clients of a dead server waiting.
  (release_ports "$port" && exec "$@") >"$STATE_DIR/$name.log" 2>&1 &
  echo $! >"$STATE_DIR/$name.pid"
}

app_command() { # <python args...>: set APP_CMD to run python in the app under test
  if [[ -n "$APP_PYTHON" ]]; then
    APP_CMD=(env -C "$STATE_DIR/app-cwd" "$APP_PYTHON" -I "$@")
  else
    APP_CMD=(env -C "$CORE_DIR" uv run --no-sync python "$@")
  fi
}

app_commit() {
  if [[ -n "$APP_PYTHON" ]]; then
    "$APP_PYTHON" -I -c "import importlib.metadata as m; print('wheel:agentflow-backend==' + m.version('agentflow-backend'))"
  else
    git -C "$CORE_DIR" rev-parse HEAD 2>/dev/null || echo unknown
  fi
}

up() {
  if [[ "$POSTGRES_URL" =~ ^postgresql://[^/]+/.+ ]]; then
    echo "E2E_POSTGRES_URL must be a server URL without a database name" >&2
    exit 1
  fi
  if [[ -e "$STATE_DIR/env" ]]; then
    echo "A stack is already recorded in $STATE_DIR; run '$0 down' first" >&2
    exit 1
  fi
  mkdir -p "$STATE_DIR" "$STATE_DIR/app-cwd"
  SECONDS=0
  boot_deadline=$BOOT_TIMEOUT

  local suffix provider_port=$E2E_PROVIDER_PORT api_port=$E2E_API_PORT worker_port=$E2E_WORKER_PORT
  local internet_port=$E2E_INTERNET_PORT
  suffix="$(date +%Y%m%d%H%M%S)_$RANDOM"
  export E2E_TENANT="stack_e2e_$suffix"
  cat >"$STATE_DIR/env" <<EOF
E2E_TENANT=$E2E_TENANT
E2E_POSTGRES_URL=$POSTGRES_URL
E2E_DATABASE_URL=$POSTGRES_URL/$E2E_TENANT
E2E_PROVIDER_URL=http://127.0.0.1:$provider_port
E2E_CORE_URL=http://127.0.0.1:$api_port
E2E_WORKER_URL=http://127.0.0.1:$worker_port
E2E_INTERNET_PROXY=http://127.0.0.1:$internet_port
E2E_CA_BUNDLE=$STATE_DIR/ca-bundle.pem
E2E_APP_DIR=$CORE_DIR
E2E_APP_COMMIT=$(app_commit)
EOF

  # The installation extension that vouches for the internal proxy (a host installation provides one in production).
  # Wheel mode runs isolated outside the checkout, so the same fixture is copied into the throwaway candidate env.
  local proxy_extension=tests.fixtures.internal_proxy
  if [[ -n "$APP_PYTHON" ]]; then
    proxy_extension=stack_e2e_internal_proxy
    cp "$CORE_DIR/tests/fixtures/internal_proxy.py" \
      "$("$APP_PYTHON" -I -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/$proxy_extension.py"
  fi

  local forward_hosts=api.openai.com,api.anthropic.com
  local -a provider_env=(
    OPENAI_API_KEY=e2e-fake-openai
    ANTHROPIC_API_KEY=e2e-fake-anthropic
    OPENAI_BASE_URL="http://127.0.0.1:$provider_port/v1"
    ANTHROPIC_API_BASE="http://127.0.0.1:$provider_port"
  )
  if [[ -n "$LIVE_OPENAI_KEY" ]]; then
    forward_hosts=""
    provider_env=(OPENAI_API_KEY="$LIVE_OPENAI_KEY")
    echo "E2E_PROVIDER_MODE=live-openai" >>"$STATE_DIR/env"
  else
    echo "E2E_PROVIDER_MODE=scripted" >>"$STATE_DIR/env"
  fi

  database_admin create "$E2E_TENANT"
  if [[ -z "$PUBLIC_SITE_HOST" && "$(uname)" == Linux ]] && sudo -n true 2>/dev/null; then
    PUBLIC_SITE_HOST=11.22.33.44
    sudo -n ip addr add "$PUBLIC_SITE_HOST/32" dev lo
    echo "E2E_PUBLIC_SITE_ALIAS=$PUBLIC_SITE_HOST" >>"$STATE_DIR/env"
  fi
  [[ -z "$PUBLIC_SITE_HOST" ]] || echo "E2E_PUBLIC_SITE_HOST=$PUBLIC_SITE_HOST" >>"$STATE_DIR/env"
  # SSRF-guarded HTTPS clients (MCP servers, OAuth issuers) reach tests/stack_e2e/fake_internet.py.
  # A previous run's files must not satisfy the readiness wait below.
  rm -f "$STATE_DIR/ca-bundle.pem" "$STATE_DIR/public-origin"
  # MCP and OAuth clients ignore HTTPS_PROXY, so the fake internet also listens on the public site host.
  start internet E2E_INTERNET env PYTHONDONTWRITEBYTECODE=1 E2E_FAKE_INTERNET_PUBLIC_HOST="$PUBLIC_SITE_HOST" \
    E2E_FAKE_INTERNET_FORWARD_HOSTS="$forward_hosts" \
    E2E_FAKE_INTERNET_FORWARD_TO="http://127.0.0.1:$provider_port" \
    uv run --no-sync --directory "$HARNESS_DIR" python "$SUITE_DIR/fake_internet.py" "$STATE_DIR" "$E2E_INTERNET_FD"
  if [[ -z "$S3_ENDPOINT_URL" ]]; then
    # In the foreground under `start`, so the image pull overlaps migration and `down` stops it. Docker picks the
    # port when it binds it; `s3_published` reads it back.
    start s3 - docker run --rm --name "$E2E_TENANT-s3" -e SERVICES=s3 -e AWS_DEFAULT_REGION=us-east-1 \
      -p "127.0.0.1::4566" "$LOCALSTACK_IMAGE"
    echo "E2E_S3_CONTAINER=$E2E_TENANT-s3" >>"$STATE_DIR/env"
  fi

  local core_env=(
    ENVIRONMENT=development
    LOCAL_DEVELOPMENT=true
    DEV_AUTH_BYPASS=true
    DEV_TENANT_NAME="$E2E_TENANT"
    TENANT="$E2E_TENANT"
    TENANT_NAMES="$E2E_TENANT"
    DATABASE_URL="postgresql+asyncpg://${POSTGRES_URL#postgresql://}/$E2E_TENANT"
    DB_POOL_SIZE=2
    DB_MAX_OVERFLOW=4
    REDIS_URL="$REDIS_URL"
    AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED=true
    ENCRYPTION_KEY=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef  # pragma: allowlist secret
    "${provider_env[@]}"
    # Platform provider keys come from the environment above, not AWS Secrets Manager.
    PLATFORM_LLM_API_KEY_SOURCE=environment
    # Background tool/sub-agent jobs run under internal proxy auth; goals are tenant-allowlisted.
    INTERNAL_API_TOKEN=stack-e2e-internal-token
    AGENTFLOW_EXTENSION_MODULES="$proxy_extension"
    GOAL_FEATURE_TENANT_ALLOWLIST="$E2E_TENANT"
    AWS_EC2_METADATA_DISABLED=true
    PYTHON_DOTENV_DISABLED=1
    HTTPS_PROXY="http://127.0.0.1:$internet_port"
    NO_PROXY=127.0.0.1,localhost
    SSL_CERT_FILE="$STATE_DIR/ca-bundle.pem"
    MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS="http://localhost:3000,http://127.0.0.1:$api_port"
    MCP_OAUTH_PUBLIC_CALLBACK_URL="http://127.0.0.1:$api_port/api/v1/mcp/oauth/callback"
    MCP_OAUTH_COMPLETION_ORIGINS=http://localhost:3000
    # Signed user tokens (tests/stack_e2e/platform_helpers.signed_user) for callers the dev bypass can't be,
    # such as non-admins: the fake internet publishes this auth service's JWKS at example.net.
    AUTH_SERVICE_ISSUER=https://example.net
    AUTH_SERVICE_AUDIENCE=agentflow-stack-e2e
    AUTH_SERVICE_JWKS_URL=https://example.net/.well-known/jwks.json
  )
  if [[ -n "$OIDC_ISSUER" ]]; then
    core_env+=( # env keeps the last value of a repeated name
      DEV_AUTH_BYPASS=false
      AGENTFLOW_EXTENSION_MODULES=
      AGENTFLOW_AUTH_DEFAULT_TENANT="$E2E_TENANT"
      AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS="[{\"issuer\": \"$OIDC_ISSUER\", \"audiences\": [\"agentflow-api\"], \"provider\": \"keycloak\", \"discovery\": true}]"
    )
  fi
  wait_for "the fake internet proxy" internet test -s "$STATE_DIR/ca-bundle.pem"
  [[ ! -s "$STATE_DIR/public-origin" ]] || echo "E2E_FAKE_PUBLIC_ORIGIN=$(cat "$STATE_DIR/public-origin")" >>"$STATE_DIR/env"
  local -a migrate_cmd sync_cmd
  if [[ -n "$APP_PYTHON" ]]; then
    app_command -m agentflow_core.scripts.db_migrate --migrations-only
  else
    APP_CMD=(env -C "$CORE_DIR" uv run --no-sync alembic upgrade head)
  fi
  migrate_cmd=("${APP_CMD[@]}")
  app_command -m agentflow_core.scripts.sync_system_catalog
  sync_cmd=("${APP_CMD[@]}")
  (env "${core_env[@]}" "${migrate_cmd[@]}" && env "${core_env[@]}" "${sync_cmd[@]}") >"$STATE_DIR/migrate.log" 2>&1
  local s3_process=-
  [[ ! -e "$STATE_DIR/s3.pid" ]] || s3_process=s3
  if [[ -z "$S3_ENDPOINT_URL" ]]; then
    wait_for "the object storage port" "$s3_process" s3_published
    S3_ENDPOINT_URL="http://$(docker port "$E2E_TENANT-s3" 4566/tcp)"
  fi
  echo "E2E_S3_ENDPOINT_URL=$S3_ENDPOINT_URL" >>"$STATE_DIR/env"
  wait_for "tenant object storage" "$s3_process" s3_available
  core_env+=(
    S3_ENDPOINT_URL="$S3_ENDPOINT_URL"
    S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT=true
    S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS="$(core_python "$S3_ENDPOINT_URL" <<<'import sys; from urllib.parse import urlsplit; print(urlsplit(sys.argv[1]).hostname)')"
    AWS_ACCESS_KEY_ID=test
    AWS_SECRET_ACCESS_KEY=test
    AWS_REGION=us-east-1
  )
  app_command -c "import asyncio, os; from agentflow_core.storage.s3_service import S3Service; asyncio.run(S3Service(os.environ['TENANT']).ensure_bucket_provisioned())"
  env "${core_env[@]}" "${APP_CMD[@]}" >>"$STATE_DIR/migrate.log" 2>&1
  echo "[stack-e2e] migrated $E2E_TENANT after ${SECONDS}s"
  enrollment_due_now

  start provider E2E_PROVIDER env PYTHONDONTWRITEBYTECODE=1 \
    uv run --no-sync --directory "$HARNESS_DIR" uvicorn --app-dir "$SUITE_DIR" \
    fake_llm_provider:app --fd "$E2E_PROVIDER_FD"
  app_command -m uvicorn agentflow_core.main:app --fd "$E2E_API_FD"
  start api E2E_API env "${core_env[@]}" WORKER_MODE=web "${APP_CMD[@]}"
  app_command -m uvicorn agentflow_core.main:app --fd "$E2E_WORKER_FD"
  # The worker also serves HTTP. Exercise inbox sign-in there, leaving the web replica on the
  # default-off contract (and without a user verifier). Both processes see the same tenant.
  local -a inbox_env=()
  if [[ -z "$OIDC_ISSUER" && -z "$LIVE_OPENAI_KEY" ]]; then
    inbox_env=(
      AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS='[{"issuer":"https://example.net/login","audiences":["stack-api"],"provider":"stack","tenant_claim":["tenant"],"jwks_url":"https://example.net/.well-known/jwks.json"}]'
      AGENT_MCP_SERVER_ENABLED=true
      AGENT_MCP_PUBLIC_BASE_URL="http://127.0.0.1:$worker_port"
      AGENT_MCP_OIDC_ISSUER=https://example.net/login
      AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT=https://example.net/login/authorize
      AGENT_MCP_OIDC_TOKEN_ENDPOINT=https://example.net/login/token
      AGENT_MCP_OIDC_CLIENT_ID=stack-mcp
      AGENT_MCP_OIDC_CLIENT_SECRET=stack-fake-login
      AGENT_MCP_TOKEN_SECRET="$(openssl rand -hex 32)"
      AGENT_MCP_ALLOWED_REDIRECT_URIS=https://www.cursor.com/agents/mcp/oauth/callback
      DECISION_INBOX_ENABLED=true
    )
    if [[ "${E2E_INBOX_FULL_TTL:-}" == true ]]; then
      echo "E2E_INBOX_EXPECTED_TTL=900" >>"$STATE_DIR/env"
    else
      inbox_env+=(AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS=15)
      echo "E2E_INBOX_EXPECTED_TTL=15" >>"$STATE_DIR/env"
    fi
  fi
  start worker E2E_WORKER env "${core_env[@]}" "${inbox_env[@]}" WORKER_MODE=worker "${APP_CMD[@]}"
  if [[ -n "${E2E_NORTHWIND_API_FD:-}" ]]; then
    # One extra API shares the migrated tenant. The original API and worker stay extension-free.
    app_command -m uvicorn agentflow_core.main:app --fd "$E2E_NORTHWIND_API_FD"
    start northwind E2E_NORTHWIND_API env "${core_env[@]}" WORKER_MODE=web \
      AGENTFLOW_EXTENSION_MODULES=tests.fixtures.northwind_oidc \
      AGENTFLOW_SCOPE_DIRECTORY_PROVIDER=northwind AGENTFLOW_SCOPE_RESOLVER_PROVIDER=northwind \
      AGENTFLOW_TENANT_MAPPING_PROVIDER=northwind AGENTFLOW_RUNTIME_AUTH_PROVIDER=northwind \
      RUNTIME_SCOPE_PARTITIONING_ENABLED=true RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED=true \
      AGENTFLOW_RUNTIME_SESSION_SECRET="$(openssl rand -hex 32)" "${APP_CMD[@]}"
    echo "E2E_NORTHWIND_URL=http://127.0.0.1:$E2E_NORTHWIND_API_PORT" >>"$STATE_DIR/env"
  fi
  release_ports

  wait_for "the scripted provider" provider curl -fsS "http://127.0.0.1:$provider_port/health"
  wait_for "the core API /health" api curl -fsS "http://127.0.0.1:$api_port/health"
  wait_for "the core API /ready" api curl -fsS "http://127.0.0.1:$api_port/ready"
  if [[ -n "${E2E_NORTHWIND_API_PORT:-}" ]]; then
    wait_for "the Northwind API" northwind curl -fsS "http://127.0.0.1:$E2E_NORTHWIND_API_PORT/ready"
  fi
  wait_for "the core worker /health" worker curl -fsS "http://127.0.0.1:$worker_port/health"
  wait_for "the worker to enroll the tenant budget funder" worker worker_enrolled
  echo "E2E_BOOT_SECONDS=$SECONDS" >>"$STATE_DIR/env"
  echo "Stack E2E is up in ${SECONDS}s (tenant $E2E_TENANT); state and logs in $STATE_DIR"
}

down() {
  [[ -e "$STATE_DIR/env" ]] || return 0
  set -a
  # shellcheck disable=SC1091
  source "$STATE_DIR/env"
  set +a
  local pidfile
  for pidfile in "$STATE_DIR"/*.pid; do
    [[ -e "$pidfile" ]] || continue
    pkill -TERM -P "$(cat "$pidfile")" 2>/dev/null || true
    kill -TERM "$(cat "$pidfile")" 2>/dev/null || true
    rm -f "$pidfile"
  done
  POSTGRES_URL="$E2E_POSTGRES_URL" database_admin drop "$E2E_TENANT"
  [[ -z "${E2E_S3_CONTAINER:-}" ]] || docker rm -f "$E2E_S3_CONTAINER" >/dev/null 2>&1 || true
  [[ -z "${E2E_PUBLIC_SITE_ALIAS:-}" ]] || sudo -n ip addr del "$E2E_PUBLIC_SITE_ALIAS/32" dev lo || true
  rm -f "$STATE_DIR/env"
  echo "Stack E2E is down (dropped $E2E_TENANT)"
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  test)
    shift
    # Leading tests/stack_e2e/... paths replace the default target (the whole suite).
    targets=()
    while [[ "${1:-}" == tests/stack_e2e/* ]]; do
      targets+=("$1")
      shift
    done
    ((${#targets[@]})) || targets=(tests/stack_e2e)
    # Real-provider tests (marked real_api) run only on a live stack, and only they do.
    markers="stack and not real_api"
    [[ -z "$LIVE_OPENAI_KEY" ]] || markers="stack and real_api"
    trap down EXIT
    up
    (cd "$HARNESS_DIR" && set -a && source "$STATE_DIR/env" && set +a &&
      uv run --no-sync pytest "${targets[@]}" -m "$markers" --confcutdir=tests/stack_e2e -p no:cacheprovider "$@")
    ;;
  *)
    echo "usage: $0 up|down|test [pytest args]" >&2
    exit 2
    ;;
esac
