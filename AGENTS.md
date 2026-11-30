# AGENTS.md - AgentFlow

## Project
Production AI agent framework: FastAPI backend, modular agents with tool-sharing, knowledge base (RAG), real-time streaming. No frontend in this repo.

## Companion Repo Context
- **Core alphas**: Honeycomb and Syncly alpha feature/fix PRs target `alpha/shared`.
  Follow the shared release workflow below and preserve both consumer baselines.
- **AgentFlow Core**: canonical `esconsulting-io/agentflow`; stable upstream work uses
  the default branch. Customer content belongs in `AgentFlowExtension` packages.
- Client applications (a web UI and the application API that owns records and mentions) live in their own
  repositories. Cross-repo agent-chat work usually spans client mention UI, application data providers, and AgentFlow
  runtime hydration/enrichment.

## Shared Core alpha PR and delivery process

All Honeycomb and Syncly Core alpha work branches from and targets `alpha/shared`
in canonical `esconsulting-io/agentflow`. Fetch the branch before starting. Stable
upstream work uses the default branch; SDK prereleases follow their separate process.
Neither alpha version ordering nor commit ancestry alone proves that another release
line's behavior survived.

Follow the current [shared alpha release workflow](https://github.com/SynclyUS/syncly-engineering-plugin/blob/main/organization/skills/agentflow-alpha-release/SKILL.md)
and its publication/pin reference directly from `main`; installation is not required.
This supersedes older repo-local instructions permitting release from any branch or
using the legacy Syncly integration branch as a publishing source.

Before selecting a release:

1. Read Core and both consumer repositories' current instructions, pins, manifests,
   compatibility receipts and workflows. Required baselines include both adopted
   releases, the latest alpha on each legacy line, the latest shared alpha, the
   fetched shared head, and any unreconciled legacy branch work.
2. Run the workflow's read-only lineage checker against every required baseline.
   Review complete two-tree patches and classify removals, replacements, configuration,
   dependencies and migrations. Preserve both consumers' behavior; intentional removals
   require explicit reviewed scope. Preserve historical migration bytes and prove both
   populated upgrade paths on disposable databases. Do not reset or stamp tenants.
3. Verify Core checks, release contracts, an unpublished installed sample wheel and
   both consumer compositions. Record the reviewed candidate tree and recheck the
   eventual merged head against it. Stop for missing evidence or failed compatibility.
4. Immediately before tagging, refresh all baselines and `origin/alpha/shared`.
   Publish one unused immutable alpha from only its exact verified merged head through
   `.github/workflows/alpha-release.yml`. Never move tags or replace release assets.
5. Prepare separate adoption PRs for requested consumers against that same shared
   release. `agentflow-package.lock` selects the exact version without `v`; retained
   `agentflow-source.lock` is a separate legacy source-mode pin. Verify each requested
   composition against the published artifacts and its current PR head.

A merge that automatically deploys is a rollout action. Syncly extensions `main`
merges start qualification, immutable image publication and the monitored dev-next
infrastructure rollout; Core merge or alpha publication alone does not deploy Syncly.
Follow the current consumer publishing workflows, including exact-digest verification
and reviewed recovery paths. Never dispatch infrastructure directly. Honeycomb adoption
and promotion remain separate; do not change an unrequested consumer pin.

Report Core PR/merge, shared alpha publication, per-consumer pin/merge, image publication,
infrastructure rollout and live verification separately, including exact source SHAs,
hashes, run URLs and unresolved checks. Preparing a release does not authorize merge or
deployment. Production promotion requires explicit authorization. `CLAUDE.md` links here;
maintain canonical instructions rather than duplicating them.

Keep local investigation notes and generated evidence in an ignored `.scratch/` directory or outside the checkout.

## Quick Start
```bash
uv sync --locked
uv run python -m uvicorn main:app --reload --port 8000 --log-config config/uvicorn_logging.json   # Local dev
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
- **Diagnostics redaction**: Use `framework/security/redaction.py` (`redact_text`, `redact_value`) for tool errors and externally visible diagnostics so nested secrets are removed while LLM token metric keys remain intact.
- **UI icon wire contract**: Every bundled agent/tool/artifact/mention/KB/event icon is an exact key from `framework/ui_icon_contract.py` (`UI_ICON_KEYS`); clients map each key to a glyph. Never normalize values or add compatibility aliases; change the producer to the canonical key. Adding a key is a contract change every client must render. AF003 (`scripts/check_icon_contract.py`, CI lint and pre-commit) rejects bundled Python/YAML producers outside that set; `tests/unit/framework/test_ui_icon_contract.py` keeps the KB and timeline vocabularies inside it. Default mentions to `keyword-tag`.
- **Bundled content packs**: any directory under `content_packs/` is a bundled pack with the same layout as a content root (`prompts/`, `mentions/`, `entity_resolvers/`, …). Their prompt blocks, mention definitions, and entity resolvers load generically when present unless `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=false`; a checkout with no packs loads nothing. Customer-owned content belongs in an `AgentFlowExtension`, not this directory. The framework hardcodes no pack name.
- **Python**: CI/Docker use `.python-version` (currently Python 3.11); package metadata allows Python 3.11.5 through 3.12 (`>=3.11.5,<3.13`).
- **Database**: Database-per-tenant architecture. Migrations start at `0001_baseline_schema.py`.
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
```bash
# Format & lint
uv run ruff check . --fix && uv run ruff format .

# Test
uv run pytest tests/unit -m "not real_api and not live" --no-cov
uv run bash scripts/run_ci_tests.sh                                  # CI gate
uv run pytest tests/unit tests/component -m "not real_api and not live" --no-cov

# Database
make db-migrate                    # Run migrations
uv run python scripts/migrate_tenants.py  # Tenant-aware runner
uv run alembic heads                   # Check for conflicts

# Docker
make dev          # Development
make start        # Production
make test         # Run unit and component tests with uv
make db-shell     # psql shell
```

## Environment
- Copy `.env.sample` to `.env` and fill in credentials
- `.python-version` — canonical Python version
- `uv.lock` — canonical dependency lockfile
- `pyrightconfig.json` — type checking (basic mode)
- Database: set `DATABASE_URL` for PostgreSQL; `AGENTFLOW_ALLOW_NO_DATABASE=true` is only for explicit health/docs-only startup.
