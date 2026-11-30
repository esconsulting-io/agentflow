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
- **Agent registration**: `AgentFactory.register_implementation()` in `agents/__init__.py` — not decorators.
- **@sub_agent**: Parameter is `parents=` (names of parent agent(s) that can invoke this sub-agent). Base class is `SubAgent`, not `Agent`.
- **@tool runtime**: Code-defined tools may not use `**kwargs`; declare a required keyword-only
  `runtime: ToolRuntimeContext` only when runtime capabilities are needed. Plain tools do not inherit agent LLM
  settings or `request_context`. Every direct `Tool.run(...)` caller must supply an explicit runtime; there is no
  ambient fallback.
- **LLM models**: framework code names no model id. Every LLM call resolves its model through the tenant model
  waterfall in `framework/services/tenant_llm_service.py` (explicit choice -> tenant Default model -> cheapest enabled
  model with the call's required capabilities -> `TenantModelPolicyError`); framework-owned calls use
  `resolve_task_model(task, require_...)`. No temperature defaults; max tokens are named constants beside each task.
- **Tool result caching**: `@tool(cache="never" | "threshold" | "always")` owns when caching occurs. Every cached
  tool must register exactly one domain summarizer; retrieval/cache-read tools stay `cache="never"`.
- **Tool argument locks**: a tenant admin fixes an argument of a code-defined tool in
  `tools.configuration["locked_arguments"]` (`PATCH /api/v1/tools/{tool_id}`). A locked argument is absent from the
  model's schema, refused when supplied, and filled in by `Tool.run(locked_arguments=...)` before validation; the tool
  function reads it as an ordinary argument. An unset model argument (`JsonSchemaModelArgument` for a chat model,
  `ImageGenerationModelId` for an image model; the type names the kind and its default), reasoning-effort argument,
  or council-models argument (`CouncilModels` marked `WorkspaceDefaultCouncilModels`, which seats the workspace
  default council models, the first `council_size` when set) is filled the same way with the value it runs with
  (`framework_filled_arguments`), and
  a tool call's input shown to people is the emitted arguments plus those filled values; the row replayed to the
  model keeps only what it emitted. Never add a decorator option or a per-tool branch for this: expose the
  choice as a typed optional argument and let `framework/tools/argument_locks.py` handle the lock.
- **Tool result size**: tools return their natural output; never cap, chunk, or cache a result only to fit the
  context window. `framework/tools/result_bounding.py` fits every tool and sub-agent result (native, custom, MCP)
  to the active model's budget (10% of its context window, measured with the existing local token estimator)
  right before each LLM request. History compaction measures these same previews
  while retaining the original messages and saved tool results. A trimmed result becomes a `tool_result_truncated_preview` envelope listing each cut by path plus a `get_cached_result` retrieval
  id, and `get_cached_result(cache_id, path, offset/limit | start_char)` pages back the complete stored value for
  `cr_`, `art_`, and tool-call ids alike. Object pages enumerate sorted keys with `offset`/`limit` and
  `next_offset`, starting at zero independently of preview order. Adding `query` searches the addressed text or
  list instead (case-insensitive literal): text matches report `start_char` offsets to page from, list matches
  report item indices and locators with bounded previews and `matched_values`, and every search page fits the
  budget with `total_matches` and a `next_start_char` / `next_offset` cursor. History compaction counts each tool
  message in the fitted form the model receives. Shortened authored summaries retrieve their saved summary with
  `view="summary"`; the default view retrieves the original tool output.

## Decorators Cheat Sheet
Every extension point is a single decorator or function call, all evaluated at import time. Full details in `.cursor/rules/02-agents-and-tools.mdc`.

| Decorator / Call | Purpose | Registers into | When it fires |
|---|---|---|---|
| `@agent(...)` | Configure the main agent class | `cls._agent_config` (read by `AgentFactory`), `cls._agent_definition` | Import of `agents/main_agent.py` |
| `@sub_agent(..., parents=[MAIN_AGENT_NAME])` | Configure a sub-agent + declare its parent(s) | `cls._agent_config`, `cls._sub_agent_definition` (parents, handoff model, approval, evictability, progress) | Import of `agents/<sub>.py` |
| `@tool(..., auth=..., supports_async=..., cache="never", required_artifacts=..., required_skills=...)` | Register a callable tool definition with explicit auth/async/result-cache contracts and the artifact types and skills it needs (a tool with `required_skills` also depends on `load_skill`). The model-facing description is `description=` or the docstring summary; each parameter's schema description comes from its docstring `Args:` entry or `Annotated[..., Field(description=...)]`. Bundled consumers are declared in `agents/tool_defaults.py` | `tool_registry` | Import of `tools/**.py` |
| `@artifact(name="...", ...)` in `artifacts/<type>/ARTIFACT.py` | Register an artifact type + its summarizer + its teaching prompt | `_DEFAULTS` + `_SUMMARIZERS` + `_STRICT_TYPES` | Import of the `ARTIFACT.py` during discovery |
| `register_cached_tool(tool_name=..., summarizer=fn)` next to `@artifact` | Wire a tool's result cache to use the sibling artifact summarizer | `_REGISTRY` in `framework.tools.result_summarizers` | Same import as `@artifact` |
| `@prompt_block(name, agents=...)` | Register a lazy async prompt-block builder | `prompt_block_registry` | Discovery/import of `prompts/dynamic/<name>/PROMPT.py` |
| `static_block(name, content, ...)` | Register a static prompt block | Same registry as `@prompt_block` | Import time |
| `@entity_resolver(system)` | Resolve `@mentions` from a given system to LLM context | `_resolvers[system]` | Import of `framework/context/resolvers/*.py` |
| `system_kb(id, name, agents=[...], ...)` | Declare a knowledge base that syncs to every tenant DB | `SYSTEM_KB_SPECS` (framework-wide; `load_tenant_system_kb_specs` adds the tenant's `KB.yaml` template specs) → synced during `bootstrap_tenant()` | Import of the declaring module |
| `load_artifact_defaults()` / `register_default(...)` | Scan `artifacts/<type>/ARTIFACT.py` and upsert into the tenant `artifacts` table during bootstrap | in-memory defaults list → tenant `artifacts` table during bootstrap | Import of `framework/artifacts/defaults.py` |

Startup sequence: Phase 1 (tenant-agnostic) imports agent classes → tool modules → prompt/content modules → skills scan; Phase 2 (tenant-specific) runs `bootstrap_tenant()` to upsert agents / relationships / KBs into the tenant DB. Adding a new file under `tools/` or `prompts/` is auto-discovered — no manual import needed.

Tool definitions never declare consuming agents. `agents/tool_defaults.py` owns bundled initial assignments, and
tenant convergence owns only `agent_tools.assignment_source = 'system_default'`. User choices are durable per tool,
so later seed/sync runs preserve those rows while adding new defaults that have no user decision. Persistent tool
availability is read from active `agent_tools` rows; authorized run-only Standard tools are resolved
from the run capability/resource context in an isolated catalog and revalidated at dispatch.
The `tools.source` column (the API's `kind`) is exactly `system`, `mcp_server`, `toolkit`, or `custom`; the API's
`source` is `system` for bundled tools and `custom` otherwise, and the UI labels `system` as **Standard**. A tool is
used in runs only while `tools.available` is true and `tools.archived_at` is null (archived rows stay so history
resolves). Tool routes live in `app/endpoints/tools.py` (`/tools`, `/agents/{agent_id}/tools`). `framework/tools/catalog.py` separately lists the
small recommended set preselected by new-agent and new-sub-agent creation UIs. That recommendation is not a tool type
or eligibility rule. The submitted user selection owns optional tools; required tools are derived from agent capabilities.
Flag-only internal capabilities are not tool-catalog entries or `agent_tools` assignments; they are resolved internally and gated only by
their agent capability setting. API `tool_count` fields count active direct assignments only, excluding flag-only
capabilities and related sub-agents. Resources converge their required tools: KBs require `read_kb_document` and
`retrieval`, skills require `load_skill` plus declared skill tool requirements, artifacts require
`load_artifact_spec`, and any assigned MCP-server tool requires `list_mcp_resources` and `read_mcp_resource`.
Tool, skill, artifact and KB selections are roots of one dependency graph (`framework/services/resource_dependencies.py`):
tools include the artifact types they produce and the skills that teach them (`@tool(required_artifacts=...,
required_skills=...)`), skills include their `required_tools`, `required_artifacts:` and `required_skills:` frontmatter,
and artifacts include their `@artifact(required_tools=...,
required_skills=...)`. The same graph drives assignment convergence, runtime tool/skill/artifact catalogs, loaders,
Prompt Builder and Agent Lab (see `docs/agent-resource-dependencies.md`). `framework/services/agent_tool_requirements.py`
also manages baseline conversation/attachment/mention tools for every agent, parent controls for agents with active
children, and `message_parent` for agents with active parents. Required grants carry `_managed_by_tool_requirement`
and `_required_by` in assignment config; derived skills/artifacts are never persisted. Removing the final requirement
cleans up only managed grants and restores any earlier opt-out. Individual and global tool disable operations reject
active requirements with HTTP 409.

## Extension Layout (Content Primitives)
| Kind | Folder | Canonical file | Discovery |
|---|---|---|---|
| Prompt block (static) | `prompts/static/<name>/` | `PROMPT.md` (YAML frontmatter + markdown body) | Auto at startup |
| Prompt block (dynamic) | `prompts/dynamic/<name>/` | `PROMPT.py` (`@prompt_block` async func, folder name used by default) | Auto at startup |
| Artifact type | `artifacts/<type>/` | `ARTIFACT.py` with `@artifact` | Auto-discovered, then synced per tenant at bootstrap |
| Skill | `skills/<name>/` | `SKILL.md` or tenant-rendered `SKILL.md.j2` | Auto at startup |
| Code-managed KB | `knowledge_bases/<name>/` | `KB.yaml` | Synced per tenant at bootstrap |
| Entity resolver | `entity_resolvers/*.py` | functions with `@entity_resolver(system)` | Auto at startup |
| Tool | `tools/<domain>/*.py` | functions with `@tool(auth=..., supports_async=...)`; consumers live in agent manifests/DB assignments | Auto at startup |
| Connection provider | `connection_providers/<provider_id>/` | `provider.py` (`PROVIDER` connection manifest) + `tools.py` (`@tool(requires=[Connection(...)])`); copy `_template/` | Loaded before tool discovery when listed in `AGENTFLOW_CONNECTION_PROVIDERS`; its client settings are required |

Folder name is the canonical identifier. Numeric prefixes on prompt folders (`10-soul/`, `20-role/`) set explicit render order — stripped from the canonical name. Underscore-prefixed folders such as `_template/` in `prompts/`, `artifacts/`, `skills/`, and `knowledge_bases/` are copy-starting-points and are skipped by discovery; `examples/hello_extension/` is a complete runnable extension. Skills support optional kebab-case `tags`; `skills/brand/SKILL.md.j2` is rendered per tenant from the structured brand profile and tenant brand assets.

**External content**: set `AGENTFLOW_BASE_CONTENT_PATHS=/path/to/base_content` for installation base content. A configured `AgentFlowExtension` owns its additive `content_root`; each root may contain `prompts/`, `skills/`, `artifacts/`, `knowledge_bases/`, `mentions/`, and `entity_resolvers/` subdirectories; a content root that contains `context/resolvers/` fails at startup. For named content (prompts, skills, artifacts, KB templates, mention definitions), base content loads before framework built-ins and can replace generic defaults by using the same names. Bundled content packs under `content_packs/` then load their prompt blocks, mention definitions, and entity resolvers generically unless `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=false`. Extension content loads last; entries whose names collide with base/framework/pack content are skipped with a WARN log (first-wins). Entity resolvers are imported for decorator side effects and duplicate resolver systems remain invalid.

**Prompt block APIs**: the tenant-admin library is `/api/v1/prompt-blocks/{prompt_block_id}` (CRUD plus `impact`,
`revert`, `preview`, `invalidate-cache`); an agent's ordered composition is `GET`/`PUT
/api/v1/agents/{agent_id}/prompt-blocks` (`prompt_block_ids`, `expected_revision`), previewed with
`POST /api/v1/agents/{agent_id}/prompt-blocks/preview`.

**Agent APIs**: `/api/v1/agents` holds every agent, root and sub-agent (`GET`, `POST`, `GET/PATCH/DELETE
/agents/{agent_id}`), with the configuration in the detail model. `GET /agents/new-agent-template`
(`framework/agents/new_agent_template.py`) is what `POST /agents` applies to each omitted per-type id list and the one
source of every catalog's `default_for_new_agent`. Sub-agent links are `GET /agents/{agent_id}/sub-agents` and
`PUT/DELETE /agents/{agent_id}/sub-agents/{sub_agent_id}`. `agents.available` is the workspace switch: an unavailable
agent is not chatted with, run, delegated to, or assignable as a sub-agent; MainAgent is always available.

**Company context**: `prompts/dynamic/company_context/PROMPT.py` is a configurable, session-cached block (in MainAgent's default composition through its `agents=` target; user-created agents can add it) that injects HTML-escaped brand settings company name, website, and overview as `<company_context>`. Rich brand details stay in the managed `brand` skill and are loaded on demand with `load_skill("brand")`; the skill does not repeat the name, website, or overview.

**Response personalization**: response shaping is agent-owned — the `agents.voice` / `agents.style` / `agents.verbosity` columns are the single source, rendered for every agent by its `<response_preferences>` system block and overridable per call (chat request fields or the sub-agent tool schema, both merged into `RuntimeContext.agent_response_preferences`). User settings carry identity context only: `settings.personalization` hydrates the direct-only `<current_user>` block with About You fields (`aboutUser`, `nickname`, `role`, and `location`). Delegated children do not inherit that personalization; parents must pass any relevant facts explicitly. The settings PATCH rejects `voice` / `style` / `verbosity` / `customInstructions`. Prompt text is blocks-only: agent and sub-agent mutation requests reject the retired `system_prompt` / `custom_instructions` fields, and custom text must be represented by a Prompt Builder block.

**External API keys**: `framework/services/tenant_external_api_key_service.py` exposes per-tenant overrides for non-LLM provider keys (Perplexity, Exa, Parallel, NewsAPI, X bearer token, Reddit, TheirStack, TechnologyChecker, OpenCorporates, YouTube). Tools resolve the tenant override before falling back to the platform `*_API_KEY` env vars. Reads/writes go through `/api/v1/llm/config` (`provider_type="external"`). `search_web` uses the tenant's selected web search provider (`/api/v1/tenant/web-search-provider`), else its only provider with a tenant key, else the deployment default `WEB_SEARCH_PROVIDER`, else the only provider with a platform key.

**Runtime skill loading**: `tools/internal/load_skill.py` is globally registered, but it requires an agent execution context and only reads skills assigned to that agent via the DB catalog, using the exact skill names exposed in `<available_skills>` and preventing cross-agent skill probing through unassigned names or IDs.

**Inspect an agent's full catalog**: `uv run python scripts/inspect_agent.py MainAgent` or `GET /api/v1/agents/{agent_id}/manifest`.

## Common Commands
```bash
# Format & lint
uv run ruff check . --fix && uv run ruff format .

# Test
uv run pytest tests/unit -m "not slow and not real_api and not live" --no-cov
uv run bash scripts/run_ci_tests.sh                                  # CI gate
uv run pytest tests/unit tests/component -m "not slow and not real_api and not live" --no-cov

# Database
make db-migrate                    # Run migrations
uv run python scripts/migrate_tenants.py  # Tenant-aware runner
uv run alembic heads                   # Check for conflicts

# Docker
make dev          # Development
make start        # Production
make test         # Run tests in container
make db-shell     # psql shell
```

## Key Files
| Path | Purpose |
|------|---------|
| `main.py` | Entry point (thin shim, imports from `app/asgi.py`) |
| `app/asgi.py` | Actual FastAPI app: CORS, middleware, router mounting |
| `app/endpoints/prompt_blocks.py` | Tenant-admin prompt block CRUD, preview, and cache invalidation |
| `app/endpoints/agents.py` | Agent collection, detail/update/delete, new-agent template, sub-agent links |
| `app/endpoints/brand_profile.py` | Tenant brand profile CRUD/regeneration that renders the managed `brand` skill |
| `app/endpoints/tenant_settings.py` | Tenant-level brand asset URLs consumed by the brand skill and KB templates |
| `app/endpoints/document_viewer.py` | Canonical document viewer for KB documents and uploaded attachments |
| `app/endpoints/artifact_action_routes.py` | Specialized artifact action routes (podcast_episode) |
| `app/mcp_server/` | Agent-as-MCP-server (`/mcp/x/{public_id}`, gated by `AGENT_MCP_SERVER_ENABLED`); read tools plus opt-in `ask_agent` run as the user via their stored Auth0 session (`delegation.py`); AgentFlow is the OAuth server (`oauth/`), Auth0 only the upstream login |
| `framework/artifacts/follow_up.py` | Hidden root-agent follow-up trigger for `EventAction(triggers_follow_up=True)` |
| `framework/artifacts/html_safety.py` | Sandbox-contract validation for `html_canvas` / `motion_html_canvas` artifacts |
| `framework/services/root_agent_follow_up_service.py` | Shared root-agent follow-up helper (deterministic seed, idempotent re-run) |
| `agents/__init__.py` | Agent factory registration (8 agents) |
| `framework/bootstrap/startup.py` | Application startup and tenant pre-warm orchestration |
| `framework/bootstrap/tenant_bootstrap.py` | Tenant system-data convergence |
| `framework/agents/agent.py` | Base Agent class (~8478 lines) |
| `framework/models/executable.py` | Executable ABC (base for agents + tools) |
| `framework/decorators/tool.py` | @tool decorator |
| `framework/decorators/sub_agent.py` | @sub_agent decorator |
| `tools/internal/load_skill.py` | Runtime skill loader scoped to the calling agent's assigned skill catalog |
| `framework/security/redaction.py` | Shared redaction helpers for tool errors and external diagnostics |
| `framework/personalization.py` | Voice/style/verbosity option catalogs + validators (agent-owned response shaping) and the aboutUser user-settings shape |
| `framework/services/tenant_external_api_key_service.py` | Tenant-scoped external (non-LLM) API key overrides for tools, falling back to env vars |
| `framework/knowledge/knowledge_base.py` | Core KB implementation (~2604 lines) |
| `framework/knowledge/access_policy.py` | Shared KB read policy (tenant admin, public KBs, owner-created KBs) |
| `framework/database/postgresql.py` | PostgreSQL layer (~6013 lines) |
| `framework/database/connection.py` | Multi-tenant DB cache + canonical session acquisition (`get_async_session()` / `tenant_context()`) — request handlers and workers go through here |
| `framework/llm/litellm_service.py` | Multi-provider LLM abstraction (~10542 lines) |
| `framework/llm/http_client.py` | Shared LiteLLM HTTP client, provider prewarm, stale-client healing, and shutdown-safe cancellation/draining |
| `framework/prompts/block_registry.py` | Prompt block registry, decorators, cache behavior, and metadata |
| `framework/prompts/runtime_blocks.py` | Prompt block placement into system/user messages and reminders |
| `config/settings.py` | Centralized configuration |
| `app/endpoints/__init__.py` | Router registration |
| `pyproject.toml` | Ruff + pytest configuration |
| `.pre-commit-config.yaml` | Pre-commit hooks (ruff, bandit, detect-private-key) |
| `docker-compose.yml` | Services: API, Redis, PostgreSQL, Nginx, DataDog |

## Large Files (Consider Refactoring)
| File | Lines |
|------|-------|
| `framework/llm/litellm_service.py` | ~10542 |
| `framework/agents/agent.py` | ~8478 |
| `framework/database/postgresql.py` | ~6013 |
| `app/endpoints/execution.py` | ~4207 |
| `framework/knowledge/knowledge_base.py` | ~2604 |
| `framework/knowledge/vectordb/pgvector_db.py` | ~2068 |

These files have grown organically and are the main candidates for refactoring
when adding new features in their neighborhood. The general splitting
heuristic: extract cohesive method groups into `_<area>_mixin.py` files
(see `framework/agents/_prompt_mixin.py` as a pattern) or move domain-specific
concerns into sibling modules — avoid cross-cutting abstractions without
≥3 real call sites.

## Environment
- Copy `.env.sample` to `.env` and fill in credentials
- `.python-version` — canonical Python version
- `uv.lock` — canonical dependency lockfile
- `pyrightconfig.json` — type checking (basic mode)
- Database: set `DATABASE_URL` for PostgreSQL; `AGENTFLOW_ALLOW_NO_DATABASE=true` is only for explicit health/docs-only startup.
