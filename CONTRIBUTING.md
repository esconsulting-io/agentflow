# Contributing to AgentFlow

Thank you for helping improve AgentFlow. This guide covers local setup, the checks a change must pass, and what a
pull request needs.

## Development setup

Requirements: Python 3.11 or 3.12, [`uv`](https://docs.astral.sh/uv/) 0.13.4 (CI and Docker pin this version),
Docker for PostgreSQL (with pgvector) and Redis, and an API key for at least one LLM provider.

```bash
uv sync --locked
cp .env.sample .env
```

Edit `.env` for local development:

```bash
OPENAI_API_KEY=sk-...                 # docker/docker-start.sh requires this key
DATABASE_URL=postgresql://postgres:postgres@postgres:5432/agentflow
DEV_AUTH_BYPASS=true                  # local only; refused outside development environments
DEV_TENANT_NAME=agentflow
DEV_USER_ID=local-dev
TENANT=agentflow
TENANT_NAMES=agentflow
PREWARM_TENANTS=agentflow
```

Then start the stack and apply migrations:

```bash
make dev-db                # API on http://localhost:8001, PostgreSQL and Redis in Docker
make db-migrate-docker     # Alembic migrations plus the system catalog sync
make health
```

To run the API on the host instead, point `DATABASE_URL` and `REDIS_URL` at reachable services, run
`make db-migrate`, then start Uvicorn as shown in the [README](README.md). `.env.sample` documents every setting;
everything other than the database, Redis, the dev auth bypass, and one provider key is optional.

## Project conventions

The rules in [`.cursor/rules/`](.cursor/rules/) and [`AGENTS.md`](AGENTS.md) apply to every change. The ones
reviewers check most often:

- Fix the root cause. Required data has no `or`/default fallback: fail loudly instead.
- One source of truth per behavior. Delete superseded code in the same change.
- Imports are absolute (`ruff` enforces this). Format with `ruff format` at a 120-character line length.
- Comments and docstrings describe what the code is and does, not its history.
- No customer-, tenant-, or deployment-specific content in this repository. Product content belongs in an
  `AgentFlowExtension` (see [`docs/extending.md`](docs/extending.md)); hosts, tenants and credentials come from
  configuration.
- No hard-coded model ids in framework code: calls resolve through the tenant model waterfall (explicit choice,
  tenant Default model, cheapest enabled capable model, or a clear error).

## Checks

Run these before opening a pull request:

```bash
uv run ruff check . --fix && uv run ruff format .
uv run pyright
make test-quick            # fast unit suite
```

Tests go through real entry points (endpoints, services, tools) with only external HTTP stubbed; see
[`tests/README.md`](tests/README.md). Database-backed suites need the Docker stack: `make test-ci-local` runs the
CI selection. Add or change tests for any behavior you change.

Never commit secrets. CI runs gitleaks with [`.gitleaks.toml`](.gitleaks.toml); mark a confirmed fake fixture on its
line with `pragma: allowlist secret`.

## Database migrations

Add Alembic revisions under `migrations/versions/` with a reversible `downgrade`. Check for multiple heads with
`uv run alembic heads` before you push.

## Pull requests

- Keep each pull request to one change, with a description of what changed, why, and which tests ran.
- Update the documentation that describes the behavior you changed.
- A reviewer must approve before merge.
