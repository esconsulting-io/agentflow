# AgentFlow

FastAPI backend for a production AI agent framework. Modular agents with
tool sharing, knowledge bases (RAG with PGVector), SSE streaming,
database-per-tenant isolation, and cooperative cancellation. The web app is in
[`web/`](web/README.md); it and other clients talk to the backend over HTTP and
Server-Sent Events, and the backend installs and deploys without it.

## Working on the clients

[CLI development](cli/README.md) · [TypeScript SDK](packages/sdk-ts/README.md) · [Python SDK](packages/sdk-python/README.md) · [API changes and releases](docs/sdk-generation.md)

Run `make cli-setup` for the local JavaScript workspace, `make sdk-gen` after an API change, and `make cli-pack-test` to exercise the CLI and SDK as installed packages. After merging to `main`, run `make release-npm` to publish the TypeScript SDK and CLI under the public npm `core` tag.

## Run AgentFlow locally

`make up` runs the API and the web app as one local installation with no sign-in, tenant switching, scopes, or
customer extension (unless you opt in below). It requires:

- Docker with Compose v2, Python 3.11 or 3.12, and [uv](https://docs.astral.sh/uv/) 0.13.x
- Node `>=22.23.4 <25` and pnpm (`corepack enable pnpm`)
- `GH_PACKAGES_TOKEN`, a classic GitHub token with the `read:packages` scope. Only installing the web app's packages
  needs it, because the Acorn UI packages are private.

```bash
export GH_PACKAGES_TOKEN=<token>
make up
```

Open `http://127.0.0.1:5173`. It opens Chat directly and uses the real API at `http://127.0.0.1:8001`, without Auth0 or
Cloudflare. `make up` checks the prerequisites, installs the locked Python and web packages, starts this checkout's
isolated PostgreSQL and Redis containers, migrates and seeds the `agentflow` database, then starts the API and the web
app. It installs the web packages only when they are missing or `web/pnpm-lock.yaml` has changed. Everything binds to
loopback only.

The first start creates an ignored `.env.local` with a persistent encryption key. Add a model-provider key there
(`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `OPENROUTER_API_KEY`) and restart, or configure a provider on the web app's
Model Access page. Real chat needs a model key; nothing simulates responses without one.

Ctrl-C stops the API and the web app. `make local-stop` stops this checkout's storage containers and keeps
conversations, settings, and encrypted credentials. Never use this unauthenticated development mode as a hosted
deployment.

Storage uses ports 15432 and 16379, so existing development databases are left alone. If a port is taken, set
`AGENTFLOW_LOCAL_WEB_PORT`, `AGENTFLOW_LOCAL_API_PORT`, `AGENTFLOW_LOCAL_POSTGRES_PORT`, or
`AGENTFLOW_LOCAL_REDIS_PORT` in `.env.local`.

### API only

`make local` starts the same storage and API without the web app. It needs no Node, pnpm, or package token.

### Extensions

Neither command inherits `AGENTFLOW_EXTENSION_MODULES` or `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED` from your shell.
To develop an extension locally, opt in from `.env.local` and restart:

```bash
# .env.local (PYTHONPATH is relative to this checkout)
PYTHONPATH=examples/hello_extension
AGENTFLOW_EXTENSION_MODULES=hello_extension.extension
# Optional: also load the bundled packs under content_packs/
AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=true
```

## Quick start

Requirements: Python 3.11 or 3.12, Docker, an API key for one LLM provider, and
[`uv`](https://docs.astral.sh/uv/) 0.13.x (run `uv self update 0.13.4` if yours
is another version; CI and Docker use 0.13.4).

```bash
uv sync --locked
cp .env.sample .env
```

Uncomment the **Minimal local setup** block at the top of `.env`: set
`OPENAI_API_KEY` (or another provider key) and keep the Docker values for
`DATABASE_URL`, the dev auth bypass, and the tenant name `agentflow`. Then migrate
the database and start Redis and the hot-reload API. Migrate first: the API
refuses to start against an unmigrated tenant database.

```bash
make db-migrate-docker     # starts PostgreSQL; Alembic migrations plus the system catalog sync
make dev-db                # API on http://localhost:8001, PostgreSQL and Redis in Docker
make health                # liveness
curl http://localhost:8001/ready   # 200 once the tenant database is migrated and bootstrapped
```

`make doctor` diagnoses a failing setup, and `make help` lists every target.
To run the API on the host instead, see [Running on the host](#running-on-the-host).

## First chat

With `DEV_AUTH_BYPASS=true`, a request without an `Authorization: Bearer` header
acts as the local developer `dev|local-dev-user` in the `DEV_TENANT_NAME`
tenant (`DEV_USER_NAME` and `DEV_USER_EMAIL` set its display name and email).
Sending any `Authorization: Bearer` header turns the bypass off for that request:
the token is verified like any other. Agent ids are per-tenant UUIDs, so look up
the built-in `MainAgent` first:

```bash
BASE=http://localhost:8001
AGENT_ID=$(curl -s "$BASE/api/v1/agents" | jq -r '.[] | select(.name == "MainAgent") | .id')

curl -N -X POST "$BASE/api/v1/agents/$AGENT_ID/chat" \
  -H 'Content-Type: application/json' \
  -d '{"message": "Say hello in five words.", "message_id": "first-chat-1"}'
```

`message` and `message_id` (a client-chosen id for this turn) are the only
required fields. The response is a Server-Sent Events stream: each event is an
`id:` line and a `data:` line holding one JSON object whose `type` says what it
is. A first turn produces, in order:

| `type` | Meaning |
|---|---|
| `stream_accepted` | `content.conversation_id` names the new conversation; `content.recovery_stream` is the URL to resume the stream after a disconnect. |
| `stream_run_started` | The run is admitted. |
| `delta` with `content.type == "tool_progress"` | Preparation progress (`Loading conversation...`). |
| `start` | The agent began its turn. |
| `delta` with a string `content` | Answer text, chunk by chunk. |
| `end` | `content.result` is the full answer; `content.success`, token counts, and cost close the turn. |

The `end` event of that request looked like this (abridged):

```json
{"type": "end", "content": {"result": "Hello! How can I help?", "success": true, "llm_calls": 1, "models_used": ["openai/gpt-5.4-nano"]}}
```

Continue the same conversation by sending the `conversation_id` from
`stream_accepted` with a new `message_id`. Under dev bypass with
`LOCAL_DEVELOPMENT=true`, the `x-agentflow-tenant` and `x-agentflow-user-id` request headers
select a different tenant database and user id for one request (the
`snc-tenant` / `snc-userid` names are also accepted; sending both names with
different values is rejected with 400). There is no environment variable for the
default user id. Every dev-bypass user is a tenant admin, but only the default
`dev|local-dev-user` subject also administers agent resources (shared agents,
tools, and skills); with an `x-agentflow-user-id` override those routes treat you
as an ordinary member. Interactive request and response schemas are at `$BASE/docs`.

## Running on the host

Point `.env` at services reachable from your machine, then migrate and start
Uvicorn:

```bash
# .env: DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow
#       REDIS_URL=redis://localhost:6379/0
make db-migrate
uv run python -m uvicorn main:app --reload --port 8000 --log-config config/uvicorn_logging.json
```

Redis is required: budget admission is fail-closed, so every LLM request is
refused with `503` until `REDIS_URL` is reachable. Set `ENCRYPTION_KEY`
(`openssl rand -hex 32`) before saving provider keys or other tenant secrets
through the API. `make db-setup` creates a local PostgreSQL database with
pgvector without Docker.

### Health/docs-only mode

To inspect imports, `/health`, and the OpenAPI explorer without a database:

```bash
AGENTFLOW_ALLOW_NO_DATABASE=true uv run python -m uvicorn main:app --port 8000 --log-config config/uvicorn_logging.json
curl http://localhost:8000/health  # 200 {"status": "healthy"}
curl http://localhost:8000/ready   # 503 {"ready": false, "reason": "database not configured"}
open http://localhost:8000/docs
```

Tenant-backed routes such as chat need PostgreSQL, migrations, and
authentication or the local dev bypass. `DEV_AUTH_BYPASS=true` is refused
outside development environments.

### Fully local knowledge-base uploads

Knowledge-base source files use tenant-scoped S3 buckets. For local uploads,
start the optional LocalStack S3 service and point the API at it:

```bash
make local-s3-start

export S3_ENDPOINT_URL=http://localhost:4566
export AWS_ACCESS_KEY_ID=test
export AWS_SECRET_ACCESS_KEY=test
export AWS_REGION=us-east-1

make s3-create-bucket TENANT=agentflow S3_ENDPOINT_URL="$S3_ENDPOINT_URL" \
  PYTHON_BIN=.venv/bin/python
```

Use `http://localstack:4566` instead when the API itself runs in Docker Compose.
Restart the API after changing the endpoint because tenant S3 clients are cached
for the process lifetime. The LocalStack Community container keeps objects only
for the current emulator session; after restarting it, reprovision the tenant
bucket and upload the test files again. `LOCALSTACK_IMAGE` selects a different
LocalStack image.

### Attachment upload limits

Chat attachments accept up to **100 MiB (104,857,600 bytes) per file** and
25 files per message. `GET /api/v1/attachments/policy` is the authoritative
client contract.

Keep `AGENTFLOW_MAX_REQUEST_BODY_BYTES` and any upstream proxy body limit
above the per-file cap to allow multipart overhead; the API accepts 104 MiB
unless configured otherwise. Upload requests include parsing time, so clients
must allow enough time for both transfer and processing. Inline text stays
bounded at 50,000 tokens per file, with paginated `read_attachment` access to
the original. Image vision processing has a separate 20 MiB limit.

## Building on AgentFlow

Build your agents, tools, prompts, skills, and knowledge bases in an
**extension**: a Python package that AgentFlow loads by module path from
`AGENTFLOW_EXTENSION_MODULES`. Fork this repository only to contribute to the
framework itself.

[`examples/hello_extension/`](examples/hello_extension/) is a runnable
extension with one agent, one tool, one prompt block, one skill, and one
knowledge-base template. [`docs/extending.md`](docs/extending.md) walks through
it, including [adding an agent](docs/extending.md#adding-an-agent), and
documents every extension point.

Inspect what an agent has registered:

```bash
uv run python scripts/inspect_agent.py MainAgent
# or: GET /api/v1/agents/{agent_id}/manifest
```

## Architecture

Read [`docs/architecture.md`](docs/architecture.md) to trace a request
end-to-end: routing, auth, tenant context, prompt assembly, LLM call,
streaming, tool dispatch/approval, and the persistence outbox. That
document names the source files that own each step.

- `main.py`: uvicorn shim.
- `app/asgi.py`: FastAPI app, middleware, router mounting.
- `app/endpoints/`: HTTP surface (`execution.py` for `/api/v1/agents/{agent_id}/chat`).
- `framework/`: the engine (agents, tools, prompts, LLM, KB, services).
- `framework/bootstrap/`: application startup and tenant system-data convergence.
- `agents/`: built-in agent classes; `agents/__init__.py` registers them.
- `tools/`: built-in tool implementations grouped by domain.

## Common commands

```bash
# Format & lint
uv run ruff check . --fix && uv run ruff format .

# Type check
uv run pyright

# Tests (see tests/README.md)
make test-quick
make test-unit-parallel
uv run pytest tests/integration tests/security -m "not real_api and not live" --no-cov
uv run bash scripts/run_ci_tests.sh

# Migrations (Alembic)
make db-migrate                           # the database in DATABASE_URL
uv run python scripts/migrate_tenants.py  # every configured tenant database
uv run alembic heads                      # detect migration conflicts

# Dependencies
uv lock            # regenerate uv.lock after pyproject changes (use uv 0.13.4)
uv lock --check    # verify the lockfile is current (CI runs this)
```

## Further reading

- [`docs/README.md`](docs/README.md): index of the internal engineering documentation.
- [`docs-site/README.md`](docs-site/README.md): customer-facing Mintlify documentation site (`npx mintlify dev` from
  `docs-site/`).
- [`CONTRIBUTING.md`](CONTRIBUTING.md): development setup, checks, and pull request expectations.
- [`docs/deployment.md`](docs/deployment.md): Docker and container deployments, environment matrix, auth modes,
  readiness.
- [`docs/troubleshooting.md`](docs/troubleshooting.md): common startup, migration, auth, and streaming failures.
- [`AGENTS.md`](AGENTS.md): conventions and a decorator cheat sheet for coding agents and contributors
  (`CLAUDE.md` is the same file).
- [`SECURITY.md`](SECURITY.md): how to report a vulnerability.
