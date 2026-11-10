# AgentFlow

FastAPI backend for a production AI agent framework. Modular agents with
tool sharing, knowledge bases (RAG with PGVector), SSE streaming,
database-per-tenant isolation, and cooperative cancellation.

## Package consumption pilot

The `agentflow-backend` wheel includes the ASGI application, runtime content, Jinja skill templates, logging and
search configuration, core/catalog/extension migration modules, operational Python scripts, and the Deno runner
source and SDK. `agentflow-serve` starts the installed API with its packaged logging configuration.
`agentflow-migrate-tenants` runs the existing tenant migration orchestrator, including configured extension lineages.
Configure database, Redis, authentication, service credentials and a Deno 2.8.3 binary separately, as for the source
image. Database migrations are explicit operations, not an installation side effect.

```bash
# In a consumer environment, after installing an exact private wheel version:
export AGENTFLOW_EXTENSION_MODULES=your_extension.module
agentflow-serve --host 0.0.0.0 --port 8000
```

The Package runtime workflow builds candidate distributions and installs the wheel into a clean environment
outside the checkout. It verifies startup/discovery, migration planning, templated skills, logging, sandbox assets
and the server command. It uploads private CI artifacts, and does not publish a registry release or deploy a service.
Version 0.2.0 remains the existing project version until the release workflow assigns a new immutable version.
Candidate artifacts are identified by their CI commit and file hash and are not stable-release evidence.

Syncly extensions can use this through their separate opt-in package environment. Source-based consumption remains
supported: the same workflow separately verifies startup/discovery from the checkout, the existing `main:app`
Uvicorn entry point and `alembic.ini` migration lineage. Existing source-based Docker images, fork synchronization,
and Xplor composition are unchanged by this pilot. Xplor can retain its current core source pin and adopt packages
in a separate consumer PR when ready; registry access is not required by the source path.

## Tagged alpha packages

The alpha publisher uses private GitHub Release assets for the MVP. Consumers download a wheel and its dependency
snapshot with GitHub authentication, then install the wheel with uv. This is package distribution, with a download
step instead of a Python registry. No core fork or source checkout is needed in a consumer build.

Before activation, a repository administrator must enable **immutable releases** and set the repository variable
`CORE_ALPHA_RELEASES_ENABLED=true`. No token with administration permissions is required by the workflow. A consumer
needs read access to this private repository's contents/releases through a GitHub App token or fine-grained token.
Keep that token in CI secrets or the developer's credential store. Nothing in a running container needs it.

From a feature or bug-fix branch containing the package/release baseline:

```bash
# Example only: choose a new, repository-wide alpha number for every candidate.
git tag v0.3.0a1 <feature-commit>
git push origin v0.3.0a1
```

The tag triggers a clean build of that commit with package version `0.3.0a1`, without modifying the branch's version
or merging it into main. CI verifies the installed runtime before publishing a prerelease containing the wheel,
`core-requirements.txt`, and `core-release.json` (version, source commit, artifact hashes). Published assets and the tag
are locked by GitHub. Existing releases are never overwritten; failed drafts are left for inspection, and retries
use a new tag. Consumers reject mutable releases. Never move or reuse an alpha tag.

Follow-up commits can use `v0.3.0a2`. Different branches must choose different alpha numbers; a timestamp-sized alpha
number is valid. Publishing does not change a consumer's selected version or deploy an application. Syncly's separate
package image path selects the version to build. Beta/stable promotion and database-drift handling are deferred.

Pull requests run the same build/install smoke with an **unpublished** sample version. To reproduce a build locally:

```bash
python scripts/build_alpha.py --tag v0.3.0a1 --commit HEAD --output /tmp/core-alpha-candidate
```

The output must be an empty directory. These local files are QA candidates, not a published release.

## Quick start (health/docs only)

The fastest way to get a server up. Requires Python 3.11 or 3.12 and
[`uv`](https://docs.astral.sh/uv/). This boots the API process and is useful
for import, health, and OpenAPI checks; real agent chat needs the local stack
in the next section.

```bash
uv sync --locked                   # install dependencies
cp .env.sample .env                # set OPENAI_API_KEY for LLM-backed calls
AGENTFLOW_ALLOW_NO_DATABASE=true uv run python -m uvicorn main:app --reload --port 8000 --log-config config/uvicorn_logging.json
```

Smoke-test the running server:

```bash
curl http://localhost:8000/health  # liveness: {"status": "healthy", ...}
curl http://localhost:8000/ready   # readiness: 503 without a reachable DB
open http://localhost:8000/docs    # OpenAPI explorer
```

Leaving `DATABASE_URL` unset is only for explicit health/docs-only mode.
Tenant-backed routes such as `POST /api/v1/agents/{agent_id}/chat` require
PostgreSQL, migrations, and authentication or explicit local dev bypass.
`DEV_AUTH_BYPASS=true` is guarded to non-production environments.

## Quick start (full — PostgreSQL + Redis via Docker)

Use this for agent chat, conversations, artifacts, and multi-tenant work.
Requires Docker.

```bash
cp .env.sample .env
# Edit .env:
# OPENAI_API_KEY=sk-proj-...
# OPENROUTER_API_KEY=sk-or-v1-...   # optional platform default for OpenRouter chat models
# DATABASE_URL=postgresql://postgres:postgres@postgres:5432/agentflow
# DEV_AUTH_BYPASS=true
# DEV_TENANT_NAME=agentflow
# DEV_USER_ID=local-dev
# TENANT=agentflow
# TENANT_NAMES=agentflow
# PREWARM_TENANTS=agentflow
make dev-db                        # starts dev api + postgres + redis
make db-migrate-docker             # apply Alembic migrations
make health                        # confirm http://localhost:8001 is up
make doctor                        # diagnoses http://localhost:8001 by default
```

`make dev-db` uses `docker/docker-start.sh dev --with-db` under the hood.
The development container listens on `http://localhost:8001`; production
`make start` listens on `http://localhost:8000`. `make help` lists every
available target. Non-Docker local PostgreSQL is an option via `make db-setup`
(runs `scripts/local-postgres-setup.sh`).

### Fully local knowledge-base uploads

Knowledge-base source files normally use tenant-scoped AWS S3 buckets. For
local uploads, start the optional LocalStack S3 service and point the
API at it through the existing endpoint override:

```bash
make local-s3-start

export S3_ENDPOINT_URL=http://localhost:4566
export AWS_ACCESS_KEY_ID=test
export AWS_SECRET_ACCESS_KEY=test
export AWS_REGION=us-east-1
export KB_CREATION_OPERATIONS_ENABLED=true

make s3-create-bucket TENANT=agentflow S3_ENDPOINT_URL="$S3_ENDPOINT_URL" \
  PYTHON_BIN=.venv/bin/python
```

Use `http://localstack:4566` instead when the API itself runs in Docker Compose.
Restart the API after changing the endpoint because tenant S3 clients are cached
for the process lifetime. The default LocalStack Community container keeps its
objects only for the current emulator session; after restarting it, reprovision
the tenant bucket and upload the test files again. Removing `S3_ENDPOINT_URL`
and restarting the API returns it to AWS S3. A LocalStack image with licensed
snapshot persistence can be selected through `LOCALSTACK_IMAGE` without an
application-code change.

### Attachment upload limits

Chat attachments accept up to **100 MiB (104,857,600 bytes) per file** and
25 files per message. `GET /api/v1/attachments/policy` is the authoritative
client contract; the Python and TypeScript SDKs expose it as
`client.attachments.get_policy()`. The UI labels binary sizes as MB.

Keep `AGENTFLOW_MAX_REQUEST_BODY_BYTES` and any upstream proxy body limit
above the per-file cap to allow multipart overhead; the API defaults to
104 MiB. Upload requests include parsing time, so clients must allow enough
time for both transfer and processing. Storage acceptance does not imply
that an entire file fits in model context: inline text remains bounded at
50,000 tokens per file, with paginated `read_attachment` access to the original.
Image vision processing retains its separate 20 MiB limit.

## Architecture

Read [`docs/architecture.md`](docs/architecture.md) to trace a request
end-to-end: routing, auth, tenant context, prompt assembly, LLM call,
streaming, tool dispatch/approval, and the persistence outbox. That
document names the source files that own each step.

High-level pointers:

- `main.py` — uvicorn shim.
- `app/asgi.py` — FastAPI app, middleware, router mounting.
- `app/endpoints/` — HTTP surface (`execution.py` for `/api/v1/agents/{agent_id}/chat`).
- `framework/` — the engine (agents, tools, prompts, LLM, KB, services).
- `framework/bootstrap/` — application startup and tenant system-data convergence.
- `agents/` — concrete agent classes; `agents/__init__.py` registers them.
- `tools/` — tool implementations grouped by domain.

## Common commands

The CI path runs through `scripts/run_ci_tests.sh`, which first enforces unconditional skip policy via
`scripts/check_unconditional_test_skips.py` before running pytest. GitHub Actions verifies `uv.lock`, runs pip-audit,
bandit, and a gitleaks secret scan, runs ruff check plus `ruff format --check` only on changed Python files, gates
pyright as a zero-error regression check, and publishes JUnit-based test summaries under `test-reports/`.

```bash
# Format & lint
uv run ruff check . --fix && uv run ruff format .

# Type check
uv run pyright

# Tests (pytest is the source of truth; see tests/README.md)
make test-quick
make test-unit-parallel
uv run pytest tests/integration tests/security -m "not real_api and not live" --no-cov
uv run bash scripts/run_ci_tests.sh

# Migrations (Alembic)
make db-migrate                    # main database
uv run python scripts/migrate_tenants.py # tenant-aware deployment runner; needs DATABASE_URL or AURORA_*
uv run alembic heads               # detect migration conflicts

# Dependency management
uv lock                            # regenerate uv.lock after pyproject changes
uv lock --check                    # verify lockfile is current (CI runs this)
```

CI and Docker pin `uv==0.13.4`; keep your local `uv` on the same version
to avoid lockfile drift.

## Extending

Every extension point is a decorator or a folder under a known
top-level directory, discovered at import time. Full reference:
[`.cursor/rules/02-agents-and-tools.mdc`](.cursor/rules/02-agents-and-tools.mdc).
Worked examples: [`docs/extending.md`](docs/extending.md).

| Kind | Folder | Canonical file |
|---|---|---|
| Tool | `tools/<domain>/*.py` | function with `@tool(...)`; bundled consumers live in `agents/tool_defaults.py` |
| Agent / sub-agent | `agents/<name>.py` | `@agent` / `@sub_agent`, registered in `agents/__init__.py` |
| Prompt block (static) | `prompts/static/<name>/` | `PROMPT.md` (YAML frontmatter + body) |
| Prompt block (dynamic) | `prompts/dynamic/<name>/` | `PROMPT.py` with `@prompt_block` (folder name used by default) |
| Artifact type | `artifacts/<type>/` | `ARTIFACT.py` with `@artifact` |
| Skill | `skills/<name>/` | `SKILL.md` or tenant-rendered `SKILL.md.j2` (YAML frontmatter + playbook) |
| Code-managed KB | `knowledge_bases/<name>/` | `KB.yaml` |

Installation base content lives under any path in `AGENTFLOW_BASE_CONTENT_PATHS`
(comma-separated). Base content loads before AgentFlow's generic built-ins, so
it can replace prompt, skill, artifact, and KB-template defaults by using the
same folder names. Configured `AgentFlowExtension` descriptors own additive
content roots; they load last, and name collisions are skipped with a WARN log.
Descriptors may also contribute a packaged, single-head Alembic versions root.
Core migrates its lineage first, then extension lineages in deterministic order;
each extension has an isolated PostgreSQL schema and version table, and all
configured heads participate in readiness.

An extension can opt its installation into shared chat preferences with
`AgentFlowExtension(..., tenant_chat_settings=True)`. The default is `False`,
preserving per-user preferences (including Syncly). If any loaded extension
opts in, `/api/v1/settings` reads and chat execution use `tenant_config.chat_settings`;
PATCH and reset require tenant-admin authority, and responses have `user_id: null`.
HQ/account overrides continue to overlay this baseline. Apply migration
`0251_tenant_chat_settings` before enabling the flag. Shared preferences start
from application defaults; existing personal settings are neither copied nor deleted.
Turning the flag off restores the existing per-user settings. The `edit_settings`
tool's user scope rejects writes in shared mode; tenant admins use the settings API.
This flag covers the complete chat-preferences document, including personalization,
appearance, memory, and default chat agent. Agent display names remain independently
tenant-owned. Downgrading the migration removes the shared document.

Inspect what a given agent has registered:

```bash
uv run python scripts/inspect_agent.py MainAgent
# or: GET /api/v1/agents/{agent_id}/manifest
```

The tenant-admin prompt block library is `/api/v1/prompt-blocks/{prompt_block_id}`
(CRUD plus `impact`, `revert`, `preview`, `invalidate-cache`). An agent's ordered
composition is `GET`/`PUT /api/v1/agents/{agent_id}/prompt-blocks`, previewed with
`POST /api/v1/agents/{agent_id}/prompt-blocks/preview`.

## Further reading

- [`CLAUDE.md`](CLAUDE.md) / [`AGENTS.md`](AGENTS.md) — decorator cheat sheet,
  commands, key files, large-file refactor candidates (same file via symlink).
- [`docs/architecture.md`](docs/architecture.md) — request lifecycle,
  module boundaries, multi-tenancy, streaming durability.
- [`docs/deployment.md`](docs/deployment.md) — local, Docker, and ECS
  deployment runbooks, env matrix, auth modes, readiness checks.
- [`docs/troubleshooting.md`](docs/troubleshooting.md) — common startup,
  migration, auth, and streaming failures.
- [`docs/extending.md`](docs/extending.md) — folder-per-item worked examples.
- [`scripts/eval/`](scripts/eval/) — Python eval pipeline (run → judge → upload).
- Hosted eval dashboard: [`esconsulting-io/agentflow-evals`](https://github.com/esconsulting-io/agentflow-evals) — owns
  datasets, schedules, and queued batches. This repository retains the Python eval executor under `scripts/eval/`;
  configured runners claim dashboard jobs rather than scheduling a separate fixed suite in AgentFlow CI.
- [`.cursor/rules/`](.cursor/rules/) — conventions, API patterns, KB, testing.
- [`.github/workflows/`](.github/workflows/) — CI (`ci.yml`), image publication
  (`publish-image.yml`), daily PR digest (`daily-pr-digest.yml`), and Code Reviewer PR review
  (`code-reviewer.yml`; see [`docs/code-reviewer.md`](docs/code-reviewer.md)).
