# AGENTS.md - AgentFlow

## Project
Production AI agent framework: FastAPI backend, modular agents with tool-sharing, knowledge base (RAG), real-time streaming. The Vue web app lives in `web/`.

## Repository Context
- This repository is AgentFlow Core. All work branches from and targets `main`. Product and customer content belongs
  in `AgentFlowExtension` packages (`docs/guides/extensions/`, `examples/hello_extension/`), not in Core.
- The web app is in [`web/`](web/) with its own instructions in [`web/AGENTS.md`](web/AGENTS.md). It is a separate pnpm
  project: `web/pnpm-lock.yaml` is isolated from `packages/package.json` and `packages/package-lock.json` (the SDK and CLI workspace),
  which must not gain anything from `web/`. Core must install, test and deploy without `web/` or Node.
- Other client applications, such as an application API that owns records and mentions, live in their own repositories.
  Agent-chat mention work usually spans the client mention UI, application data providers, and AgentFlow runtime
  hydration/enrichment.
- All documentation lives in [`docs/`](docs/) (with scoped Mintlify instructions in [`docs/AGENTS.md`](docs/AGENTS.md)):
  published Mintlify documentation uses `.mdx` pages configured by `docs/docs.json`, while internal engineering and
  generated reference docs live alongside them as `.md` files excluded from Mintlify publishing via `docs/.mintignore`.

## Releases
- Releases are cut by the **Release cut** workflow (`.github/workflows/release-cut.yml`), never by hand; see
  `docs/releasing.md`. Never choose a version number, push a `v*` tag, move a tag or replace release assets.
- For experiments, dispatch **Preview build** (`.github/workflows/preview-build.yml`) on any branch.
- **Migrations**: preserve historical migration bytes and prove upgrades on a disposable database before merging a
  migration.

Keep local investigation notes and generated evidence in an ignored `.scratch/` directory or outside the checkout.

## Quick Start
```bash
make up                                  # API and web app together, no sign-in (needs Node and pnpm)
make local                               # The same API without the web app
uv sync --locked
uv run python -m uvicorn agentflow_core.main:app --reload --port 8000 --log-config agentflow_core/config/uvicorn_logging.json   # Local dev
make dev                                 # Docker dev
make start                               # Docker prod
```

## Rules (Shared with Cursor)
Detailed rules are in `.cursor/rules/*.mdc` and symlinked into `.claude/rules/*.md`.
Both tools read the same canonical files — edit in `.cursor/rules/` to update both.

| File | Covers |
|------|--------|
| `00-project-overview` | Directory structure, architecture, multi-tenancy, deployment |
| `01-code-conventions` | Imports, formatting (ruff, 120 chars), security, execution protocol |
| `02-agents-and-tools` | Agent roster, factory registration, all decorators (@agent, @sub_agent, @tool, @prompt_block, @entity_resolver, system_kb, artifact), LLM, skills |
| `03-api-and-streaming` | Endpoint files, URL patterns, SSE, cancellation, auth |
| `04-knowledge-bases` | RAG pipeline, PGVector, document sources, search, KB endpoints |
| `05-testing-and-ops` | Test runner, quality standards, Makefile, migrations, Docker, debugging |
| `06-pre-commit-lint` | Required pre-commit ruff checks |
| `07-enhanced-logger-usage` | EnhancedLogger keyword-only context; no `%`-style format args or stdlib `extra=` |
| `08-status-progress` | Inline progress copy via `progress_updates=(ProgressPhrase(...),)` on `@artifact`, `@tool`, and `@sub_agent` |
| `09-code-structure` | Single sources of truth, validation layering, absent vs empty, data access, endpoint shape |

## Critical Reminders
- **Formatter**: `ruff format .` (not black). Line length: 120. Config in pyproject.toml.
- **uv**: CI and Docker pin `uv==0.13.4`; keep local uv aligned before regenerating `uv.lock`.
- **Imports**: Absolute only. Relative imports banned by ruff TID rule.
- **litellm**: Pinned to an exact version in `pyproject.toml`. Versions 1.82.7 and 1.82.8 were compromised (supply chain attack, 2026-03-24); skip those two when bumping. Always verify the target release on PyPI / GitHub advisories before upgrading.
- **Datadog LLM Observability**: Keep `ddtrace>=4.15.6` for the CVE-2026-116588 (URL query obfuscation ReDoS) and CVE-2026-116589 (IAST crash) fixes, which also carries the 4.8.2 W3C baggage-header DoS fix, as well as `LLMObs.annotation_context()`, prompt tracking, and Responses API support. Use `DD_TRACE_ENABLED=true`, `DD_LLMOBS_ENABLED=true`, and a lowercase `DD_LLMOBS_ML_APP` when enabling LLM traces.
- **EnhancedLogger**: `get_logger()` returns `EnhancedLogger` (not stdlib `logging.Logger`). Format messages inline and pass context as keyword-only `event=` / `data=` (never `extra=`); `%`-style format args and unknown keywords raise `TypeError`.
- **Diagnostics redaction**: Use `agentflow_core/security/redaction.py` (`redact_text`, `redact_value`) for tool errors and externally visible diagnostics so nested secrets are removed while LLM token metric keys remain intact.
- **UI icon wire contract**: Every bundled agent/tool/artifact/mention/KB/event icon is an exact key from `agentflow_core/ui_icon_contract.py` (`UI_ICON_KEYS`); clients map each key to a glyph. Never normalize values or add compatibility aliases; change the producer to the canonical key. Adding a key is a contract change every client must render. AF003 (`rules/af_3_icon_contract.py`, run by `make rules` in CI lint and pre-commit) rejects bundled Python/YAML producers outside that set; `tests/unit/agentflow_core/test_ui_icon_contract.py` keeps the KB and timeline vocabularies inside it. Default mentions to `keyword-tag`.
- **Bundled content packs**: any directory under `content_packs/` is a bundled pack with the same layout as a content root (`prompts/`, `mentions/`, `entity_resolvers/`, …). Their prompt blocks, mention definitions, and entity resolvers load generically when present unless `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=false`; a checkout with no packs loads nothing. Customer-owned content belongs in an `AgentFlowExtension`, not this directory. The framework hardcodes no pack name.
- **Python**: CI/Docker use `.python-version` (currently Python 3.11); package metadata allows Python 3.11.5 through 3.12 (`>=3.11.5,<3.13`).
- **Database**: Database-per-tenant architecture. Migrations start at `0001_baseline_schema.py`.
- **Customer JS tool sandbox**: SugarBun is the only runtime and inspector for custom tools and toolkits
 (`agentflow_core/tools/sandbox/sugarbun_*`); AgentFlow interprets JSDoc tags itself in `agentflow_core/tools/jsdoc_tool_parser.py`
 and owns worker pooling. The `sugarbun` wheel is not on PyPI: CI and the Dockerfile build it from the public
 `esconsulting-io/sugarbun` repo at the commit in `agentflow_core/sandbox/sugarbun.ref` (`--build-context sugarbun-source=...`). JavaScript
 tools use `sandbox_mode="sugarbun"`. `python_analysis` / `python_stats` run Pyodide on single-use stateful SugarBun
 workers (`agentflow_core/tools/sandbox/worker_pool.py`, `agentflow_core/sandbox/pyodide/runner.ts`) that read only the vendored Pyodide
 assets. Loading Pyodide takes about 1.5 seconds on Linux and over a minute on macOS, where JavaScriptCore interprets
 WebAssembly; set `SANDBOX_PYTHON_STARTUP_TIMEOUT_SECONDS` for local macOS runs.
- **Test charter**: Use `.agents/skills/agentflow-test-charter/SKILL.md` whenever adding, changing, reviewing,
  auditing, consolidating, or deleting tests, or deciding whether a code change needs new coverage.
- **Query efficiency**: Use `.agents/skills/agentflow-query-efficiency-review/SKILL.md` for endpoint, service,
  worker, catalog/list, or integration changes that iterate over records or add database/remote I/O. Prove that
  request-path round trips stay bounded as cardinality grows; `asyncio.gather` does not fix an N+1.
- **Exact contracts**: Structured values are not repair suggestions. Reject malformed IDs/enums/timestamps/numbers/JSON
  objects at the boundary; avoid hidden `normalized_*` bags, `value or {}` defaults, broad coercion, compatibility
  aliases, or passing `None` into strict model fields unless null has an explicit contract meaning.
- For tool runtime, cache, argument-lock and output-size contracts, read the [runtime authoring reference](docs/runtime-authoring-reference.md#agent-and-tool-contracts).
- For decorators, startup, content discovery, branding, skills and resource assignments, use the [authoring and extension layout](docs/runtime-authoring-reference.md#decorators-cheat-sheet).
- The [source map](docs/runtime-authoring-reference.md#key-files) lists the owning implementation for each subsystem.

## Common Commands

Before every PR push, run `make test-changed` and fix any failures. It stops after 2 minutes of tests; a run that ends
with `INCOMPLETE` counts if nothing failed, so do not wait for the rest. Hosted CI runs every test after the push and
must be green before a merge.
Follow the [verification skill](.agents/skills/agentflow-code-change-verification/SKILL.md) for the full policy.
```bash
# Database
make db-migrate                    # Run migrations
uv run python agentflow_core/scripts/migrate_tenants.py  # Tenant-aware runner
uv run python -m scripts.alembic_cli heads                   # Check for conflicts

# Docker
make dev          # Development
make start        # Production
make db-shell     # psql shell
```

## Environment
- Copy `.env.sample` to `.env` and fill in credentials
- `.python-version` — canonical Python version
- `uv.lock` — canonical dependency lockfile
- `pyrightconfig.json` — type checking (basic mode)
- Database: set `DATABASE_URL` for PostgreSQL; `AGENTFLOW_ALLOW_NO_DATABASE=true` is only for explicit health/docs-only startup.
