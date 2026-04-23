# AgentFlow

FastAPI backend for a production AI agent framework. Modular agents with
tool sharing, knowledge bases (RAG with PGVector), SSE streaming,
database-per-tenant isolation, and cooperative cancellation.

## Quick start (in-memory, no database)

The fastest way to get a server up. Requires Python 3.11 and
[`uv`](https://docs.astral.sh/uv/). No PostgreSQL, no Redis — agents and
conversations run in memory.

```bash
uv sync --locked                   # install dependencies
cp .env.sample .env                # set OPENAI_API_KEY at minimum
uv run python -m uvicorn main:app --reload --port 8000
```

Smoke-test the running server:

```bash
curl http://localhost:8000/health  # {"status": "healthy", ...}
open http://localhost:8000/docs    # OpenAPI explorer
```

Leave `DATABASE_URL` unset in `.env`. The app will boot, expose endpoints,
and accept requests without any database. Persistent features
(conversations, artifacts, multi-tenant agent config) need the full
stack below.

## Quick start (full — PostgreSQL + Redis via Docker)

Use this for persistent conversations, artifacts, and multi-tenant work.
Requires Docker.

```bash
cp .env.sample .env                # set OPENAI_API_KEY and DATABASE_URL
make dev                           # starts api + postgres + redis
make db-migrate-docker             # apply Alembic migrations
make health                        # confirm http://localhost:8000 is up
```

`make dev` uses `docker/docker-start.sh dev` under the hood. `make help`
lists every available target. Non-Docker local PostgreSQL is an option
via `make db-setup` (runs `scripts/local-postgres-setup.sh`).

## Architecture

Read [`docs/architecture.md`](docs/architecture.md) to trace a request
end-to-end: routing, auth, tenant context, prompt assembly, LLM call,
streaming, tool dispatch/approval, and the persistence outbox. That
document names the source files that own each step.

High-level pointers:

- `main.py` — uvicorn shim.
- `app/asgi.py` — FastAPI app, middleware, router mounting.
- `app/endpoints/` — HTTP surface (`execution.py` for `/api/v1/agent/{id}/chat`).
- `framework/` — the engine (agents, tools, prompts, LLM, KB, services).
- `agents/` — concrete agent classes; `agents/__init__.py` registers them.
- `tools/` — tool implementations grouped by domain.

## Common commands

The CI path runs through `scripts/run_ci_tests.sh`, which first enforces unconditional skip policy via
`scripts/check_unconditional_test_skips.py` before running pytest.

```bash
# Format & lint
uv run ruff check . --fix && uv run ruff format .

# Type check
uv run pyright

# Tests (unified runner; see tests/runners/unified_test_runner.py)
uv run python tests/runners/unified_test_runner.py --profile quick   # ~30s
uv run python tests/runners/unified_test_runner.py --profile core    # ~2-3m
uv run python tests/runners/unified_test_runner.py --profile ci      # ~10-15m

# Migrations (Alembic)
make db-migrate                    # main database
bash scripts/migrate_all_databases.sh   # main + all tenant databases
uv run alembic heads               # detect migration conflicts

# Dependency management
uv lock                            # regenerate uv.lock after pyproject changes
uv lock --check                    # verify lockfile is current (CI runs this)
```

CI and Docker pin `uv==0.11.3`; keep your local `uv` on the same version
to avoid lockfile drift.

## Extending

Every extension point is a decorator or a folder under a known
top-level directory, discovered at import time. Full reference:
[`.cursor/rules/02-agents-and-tools.mdc`](.cursor/rules/02-agents-and-tools.mdc).
Worked examples: [`docs/extending.md`](docs/extending.md).

| Kind | Folder | Canonical file |
|---|---|---|
| Tool | `tools/<domain>/*.py` | function with `@tool(agent="AgentName")` |
| Agent / sub-agent | `agents/<name>.py` | `@agent` / `@sub_agent`, registered in `agents/__init__.py` |
| Prompt block (static) | `prompts/<name>/` | `PROMPT.md` (YAML frontmatter + body) |
| Prompt block (dynamic) | `prompts/<name>/` | `PROMPT.py` with `@prompt_block` |
| Artifact type | `artifacts/<type>/` | `ARTIFACT.py` with `@artifact` |
| Skill | `skills/<name>/` | `SKILL.md` (YAML frontmatter + playbook) |

Customer-specific content lives under any path in `ADDITIONAL_CONTENT_PATHS`
(comma-separated). Framework-first collision rule applies; name collisions
are skipped with a WARN log.

Inspect what a given agent has registered:

```bash
uv run python scripts/inspect_agent.py MainAgent
# or: GET /api/v1/agents/MainAgent/manifest
```

## Further reading

- [`CLAUDE.md`](CLAUDE.md) / [`AGENTS.md`](AGENTS.md) — decorator cheat sheet,
  commands, key files, large-file refactor candidates (same file via symlink).
- [`docs/architecture.md`](docs/architecture.md) — request lifecycle,
  module boundaries, multi-tenancy, streaming durability.
- [`docs/extending.md`](docs/extending.md) — folder-per-item worked examples.
- [`.cursor/rules/`](.cursor/rules/) — conventions, API patterns, KB, testing.
- [`REVIEW.md`](REVIEW.md) — architectural assessment + wave-based execution plan.
- [`.github/workflows/`](.github/workflows/) — CI (`ci.yml`), deploy
  (`deploy.yaml`), scheduled evals (`scheduled-evals.yml`).
