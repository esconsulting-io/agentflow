# Developer Ergonomics & Onboarding Audit

Fresh current-tree assessment for a strong external engineer opening AgentFlow for the first time. Scope: `AGENTS.md`, `README.md`, `docs/`, `Makefile`, `pyproject.toml`, `.env.sample`, `agentflow/examples/`, the `agentflow` SDK package, test docs, and startup scripts. Product code was not changed.

## Overall Verdict

AgentFlow's runtime shape is understandable once the engineer finds the right files, but the first-run path is not production-ready. The top-level docs now describe a simpler, friendlier system than the current code actually provides: a "no database / in-memory" quick start, unversioned `/agent/...` request flow, and dev SDK examples that do not call out required local auth settings. The actual runtime is database-first, `/api/v1`-mounted for customer routes, Auth0 or explicit dev-bypass gated, and initialized through a two-phase startup path.

The repo shape itself is plausible: `app/` for HTTP, `framework/` for engine internals, top-level `agents/`, `tools/`, `prompts/`, `skills/`, `artifacts/` for extension primitives, `agentflow/` for the Python SDK. The main problem is docs drift and discovery noise, not an inherently illegible architecture. Bias should be toward deleting or consolidating stale docs, then making one "golden path" setup guide accurate.

## Priority Findings

### P0 - The documented no-database quick start is stale and will fail real agent calls

`README.md` says the fastest start is "in-memory, no database" and that leaving `DATABASE_URL` unset lets agents and conversations run in memory (`README.md:7`, `README.md:10`, `README.md:26`). `.env.sample` repeats that `DATABASE_URL` can be left commented "to use in-memory storage" (`.env.sample:25`, `.env.sample:28`).

Current runtime code says the opposite for request paths that need tenant data. `framework/database/connection.py` says "Database is required for all operations" (`framework/database/connection.py:5`), raises when `DATABASE_URL` is missing while building a tenant DB (`framework/database/connection.py:115`), and raises when no tenant can be resolved (`framework/database/connection.py:189`). Auth dev mode defaults to a `seed` tenant only when no DB URL exists (`app/middleware/auth0_middleware.py:716`), which still cannot build a DB URL later.

Impact: a new engineer can boot `/health`, then hit SDK/API calls and get authentication or database errors after trusting the quick start. This is the highest-friction onboarding bug because it invalidates the first 20 minutes.

Proposed action: **localized cleanup**. Replace the README "in-memory" path with a "server boots without DB, meaningful agent calls require Postgres" path. Update `.env.sample` to make `DATABASE_URL`, `TENANT` or `DEV_TENANT_NAME`, and `DEV_AUTH_BYPASS=true` explicit for local SDK/API testing. Keep `/health` as a no-DB smoke test only.

### P0 - Canonical route docs disagree with mounted runtime routes

`docs/architecture.md` says `POST /agent/{id}/chat` is canonical (`docs/architecture.md:11`) and shows direct `/agent/...` routes in the lifecycle diagram (`docs/architecture.md:18`). The same document says routers are dual-mounted under legacy prefixes and `/api/v1` (`docs/architecture.md:72`).

Current `app/asgi.py` says every customer-facing router is mounted exactly once under `/api/v1` and legacy paths are gone (`app/asgi.py:243`, `app/asgi.py:245`). The execution router still has local prefix `/agent` (`app/endpoints/execution.py:97`) and chat is `/{id}/chat` inside that router (`app/endpoints/execution.py:405`), so the actual customer URL is `/api/v1/agent/{id}/chat`. The SDK correctly uses `/api/v1/agent/{id}/chat` (`agentflow/conversations.py:162`), but its docstring still references `POST /agent/{agent_id}/chat` (`agentflow/runs.py:122`), and `agentflow/README.md` describes the server contract as `/agent/{agent_id}/...` (`agentflow/README.md:50`).

Impact: external engineers will waste time debugging 404s or wondering whether the SDK, OpenAPI, or architecture doc is authoritative.

Proposed action: **localized cleanup**. Make `/api/v1/agent/{id}/chat` the only documented customer path in `docs/architecture.md`, `agentflow/README.md`, and SDK docstrings. Keep a short note that internal/fixed webhooks are exceptions, matching `app/asgi.py`.

### P0 - Local SDK examples omit the server settings that make dev auth work

`agentflow/examples/README.md` tells users to run `uv run agentflow login --endpoint http://localhost:8000 --method dev` (`agentflow/examples/README.md:8`), and `agentflow/README.md` says dev auth only works against `DEV_AUTH_BYPASS=true` (`agentflow/README.md:30`). But the top-level quick start does not set `DEV_AUTH_BYPASS=true`, `DEV_TENANT_NAME`, or a database URL, and `.env.sample` does not include a local-dev auth block near the required first-run keys.

Runtime auth requires credentials unless `DEV_AUTH_BYPASS` is true (`app/middleware/auth0_middleware.py:801`, `app/middleware/auth0_middleware.py:808`). The dev user derives tenant from `DATABASE_URL` or falls back to `seed` (`app/middleware/auth0_middleware.py:716`).

Impact: the examples look runnable, but a fresh local server will reject them or fall through to missing tenant/database setup.

Proposed action: **localized cleanup**. Add a "Local SDK quick start" block:

```bash
cp .env.sample .env
printf '\nDEV_AUTH_BYPASS=true\nDATABASE_URL=postgresql://postgres:postgres@localhost:5432/agentflow_${USER}\n' >> .env
make db-setup
uv run python -m uvicorn main:app --reload --port 8000
uv run agentflow login --endpoint http://localhost:8000 --method dev
uv run python agentflow/examples/01_quickstart.py
```

Adjust exact database name for Docker vs local Postgres, but make the dependency chain explicit.

### P1 - Configuration docs are long but not decision-oriented

`.env.sample` includes useful production details, but first-run requirements are buried among Anthropic cache settings, Auth0, AWS, Datadog, evals, Vapi, NewsAPI, and provider keys. `OPENAI_API_KEY=xxx` and `PERPLEXITY_API_KEY=xxx` are uncommented (`.env.sample:185`), making placeholder credentials look active. Auth0 docs claim endpoints return `501 Not Implemented` when Auth0 is not configured (`.env.sample:94`), but auth dependencies currently raise `401 Authentication required` when no bearer credential is supplied (`app/middleware/auth0_middleware.py:808`).

Impact: engineers cannot quickly answer "what do I need for local chat, local RAG, production Auth0, worker mode, or LLM observability?"

Proposed action: **structural sign-off**. Split `.env.sample` into a compact runnable `.env.example` or top-of-file "minimum modes" table, then leave advanced knobs below. Suggested modes:

- Health-only boot: `OPENAI_API_KEY`, no DB, only `/health` and `/docs`.
- Local agent dev: `DATABASE_URL`, `DEV_AUTH_BYPASS=true`, optional `DEV_TENANT_NAME`, `OPENAI_API_KEY`.
- Docker local: `DATABASE_URL` matching compose Postgres, `REDIS_URL`, `DEV_AUTH_BYPASS=true`.
- Production: Auth0 domain/audience/issuer, tenant DB/Aurora settings, Redis, Datadog.

### P1 - Architecture docs are valuable but stale at the exact runtime boundary a newcomer needs

`docs/architecture.md` is the right kind of document: it traces auth, tenant context, prompt assembly, LLM streaming, tool dispatch, outbox, and module boundaries. But its request entry path and router-mount description are stale (`docs/architecture.md:11`, `docs/architecture.md:72`). That makes the whole trace feel suspect even where it is otherwise useful.

Impact: engineers lose trust in the architecture doc and fall back to source spelunking.

Proposed action: **localized cleanup**. Refresh only the stale boundary facts, then add a "Verified against" footer naming `app/asgi.py`, `app/endpoints/execution.py`, `framework/bootstrap/startup.py`, and `framework/database/connection.py`. Avoid expanding the doc.

### P1 - Runtime boundaries are split cleanly, but the repo does not advertise the split clearly enough

The actual source layout is legible after inspection:

- `main.py` imports `app.asgi:app`.
- `app/asgi.py` owns FastAPI app construction, middleware, and route mounting.
- `app/lifespan.py` owns startup, worker mode, LLM prewarm, outbox/batch/scheduled workers.
- `framework/bootstrap/startup.py` owns two-phase initialization and content/tool discovery.
- `framework/` owns engine internals.
- Top-level `agents/`, `tools/`, `prompts/`, `skills/`, `artifacts/` are extension surfaces.
- `agentflow/` is the Python SDK, not the server.

README gives a partial version (`README.md:54`), but does not name `app/lifespan.py`, `framework/bootstrap/startup.py`, or the SDK/server distinction. The package metadata also centers `agentflow/README.md` as the project readme for packaging (`pyproject.toml:7`), which is right for the SDK but confusing in a monorepo-style backend repo unless the top-level README explicitly says "this repo also packages the SDK."

Impact: a newcomer may search `agentflow/` for the backend entry point because it is the installable package name.

Proposed action: **localized cleanup**. Add a "Map of the repo" section to README with 8-10 bullets and explicitly state: "Server code is not under `agentflow/`; `agentflow/` is the client SDK shipped from this repo."

### P1 - Test docs describe an intended taxonomy, not the current tree

`tests/README.md` says there is `tests/pytest.ini` (`tests/README.md:15`), but pytest config actually lives in `pyproject.toml`. It describes component subdirectories as only agents/knowledge/tools/streaming (`tests/README.md:79`), while the current tree also has batch, concurrency, endpoints, llm, and models. It documents performance `benchmarks/`, `load_tests/`, `evaluation/`, and `stress_tests` (`tests/README.md:98`), but `tests/performance` currently only contains minimal files. It says each test directory has its own `conftest.py` (`tests/README.md:154`), which is not true for several listed directories.

There is also a second test guidance file, `tests/TESTING_GUIDELINES.md`, with a useful philosophy but a noisy, emoji-heavy style and broad historical claims. The two docs are not reconciled.

Impact: an external engineer cannot reliably choose quick vs core vs CI tests or where to place a new test without checking the filesystem.

Proposed action: **structural sign-off**. Replace `tests/README.md` with a current, terse "How to run / where to put tests" doc sourced from `pyproject.toml` markers and `tests/runners/unified_test_runner.py`. Fold any still-useful testing philosophy from `TESTING_GUIDELINES.md` into that file, then delete or archive the duplicate.

### P2 - Docker/local startup scripts drift from current env naming and ports

`Makefile` documents `make dev` as the main Docker dev path and health on port 8000 (`README.md:37`, `README.md:40`). `docker/docker-start.sh dev` actually starts `agentflow-dev` and prints a development URL on port 8001. The script also defines `ENV_EXAMPLE="$PROJECT_DIR/.env.example"` while the repo ships `.env.sample`, and its generated `.env` is a separate minimal template rather than copying `.env.sample`.

Impact: Docker-first developers get a different shape than README-first developers, and the source of truth for env keys is unclear.

Proposed action: **localized cleanup**. Decide whether Docker dev should be 8000 or 8001 in docs, then align README, `make urls`, health checks, and script output. Rename script variable/comments to `.env.sample` or introduce a real `.env.example`.

### P2 - Generated artifacts and caches make first exploration noisy

The current tree exposes many `__pycache__` directories under `tests/`, `agentflow/examples/`, `agentflow/`, and `scripts/`, plus committed-looking test result JSON under `tests/results/`. `rg --files` and `find` return these alongside real source files, which makes first-pass discovery harder.

Impact: not a runtime bug, but it makes the repo feel less curated and increases search noise.

Proposed action: **localized cleanup**. Ensure caches/results are ignored and removed from the tracked tree if tracked. Keep only `.gitkeep` or intentionally curated fixtures/results.

### P2 - Extension docs are good, but tool/RAG/debugging workflows need one-page recipes

`docs/extending.md` is strong for prompts, artifacts, and skills. It does not give the same worked "first tool" recipe, and there is no equivalent "debug a streaming turn", "debug KB retrieval", or "inspect effective tenant config" guide. README points to `.cursor/rules/*` for these topics, but those are agent-instruction references rather than human onboarding docs.

Impact: experienced engineers can infer by reading source and tests, but production-readiness onboarding should provide command-level recipes.

Proposed action: **structural sign-off**. Add one concise `docs/debugging.md` or append a small "Operational recipes" section to `docs/architecture.md`:

- Inspect an agent manifest: `uv run python scripts/inspect_agent.py MainAgent`.
- Check route shape: `/docs` and `/api/v1/agent/{id}/chat`.
- Debug streaming: where SSE events are encoded and where cancellation is handled.
- Debug RAG: where KBs are loaded, where PGVector search lives, and one search endpoint/example.
- Debug tools: where discovery imports modules and how to print a tool schema.

Keep this to recipes, not another sprawling architecture essay.

## Proposed Documentation Plan

1. **Fix first-run truth.** Update README and `.env.sample` so no-DB is only a health/docs boot, not a working agent mode. Add explicit local dev auth and tenant setup.
2. **Normalize URL vocabulary.** Replace unversioned customer paths with `/api/v1/...` in architecture, SDK docs, examples, and docstrings.
3. **Consolidate test docs.** Make one current test guide. Delete or archive stale duplicate guidance.
4. **Clarify repo map.** Add the runtime ownership map to README, especially `app/lifespan.py`, `framework/bootstrap/startup.py`, and `agentflow/` as SDK.
5. **Add recipe-level debugging docs.** Prefer one short operational recipe page over more broad reference docs.
6. **Clean discovery noise.** Remove or ignore generated caches/results from source discovery.

## Suggested README Replacement Skeleton

```markdown
# AgentFlow

FastAPI backend plus Python SDK for Syncly's agent runtime.

## What Runs Where
- Server entry: main.py -> app/asgi.py
- Startup/workers: app/lifespan.py and framework/bootstrap/startup.py
- Runtime engine: framework/
- Extension primitives: agents/, tools/, prompts/, skills/, artifacts/
- Python client SDK: agentflow/

## Quick Start: Health-Only Boot
uv sync --locked
cp .env.sample .env
uv run python -m uvicorn main:app --reload --port 8000
curl http://localhost:8000/health

This verifies import/startup only. Agent chat requires a tenant database.

## Quick Start: Local Agent Chat
cp .env.sample .env
# set OPENAI_API_KEY, DATABASE_URL, DEV_AUTH_BYPASS=true
make db-setup
uv run python -m uvicorn main:app --reload --port 8000
uv run agentflow login --endpoint http://localhost:8000 --method dev
uv run python agentflow/examples/01_quickstart.py

## Docker Dev
...

## Canonical API
POST /api/v1/agent/{agent_id}/chat
GET /api/v1/agents/{agent_name}/manifest

## Common Tasks
...
```

## Sign-Off Classification

Localized cleanup items can be done independently and should be required before production-readiness sign-off:

- README no-DB quick start correction.
- `.env.sample` first-run/auth/database corrections.
- `/api/v1` route wording fixes in docs and SDK docs.
- Docker port/env naming alignment.
- Cache/result discovery cleanup.

Structural sign-off items need a maintainer decision because they change documentation ownership:

- Consolidate test docs and delete stale duplicate guidance.
- Decide whether `.cursor/rules/` remain engineering-agent-only references or become human docs.
- Add a short operational recipes doc instead of expanding README/architecture further.
- Decide whether `agentflow/` SDK packaging should stay in this repo long-term and document that boundary explicitly.
