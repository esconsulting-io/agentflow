# Runtime authoring reference

## Agent and tool contracts

- **Questions for a person** use `ask_question` in a persisted conversation with an authenticated human owner.
  A scheduler must supply a verified human delegation. Pass one to three questions with distinct IDs, prompts,
  optional choices and optional `allow_multiple`. Users can always type an answer. The tool returns pending
  immediately. Continue independent work and handle the answer or skip in the original chat. Never convert a
  decision into a tool approval. See the [decision inbox runbook](operations/decision-inbox.md).
- **Agent registration**: `agentflow_core/bundled/agents/__init__.py` discovers decorated bundled classes and registers their configured names with `AgentFactory` at startup.
- **@sub_agent**: Parameter is `parents=` (names of parent agent(s) that can invoke this sub-agent). Base class is `SubAgent`, not `Agent`.
- **@tool runtime**: Code-defined tools may not use `**kwargs`; declare a required keyword-only
  `runtime: ToolRuntimeContext` only when runtime capabilities are needed. Plain tools do not inherit agent LLM
  settings or `request_context`. Every direct `Tool.run(...)` caller must supply an explicit runtime; there is no
  ambient fallback.
- **LLM models**: framework code names no model id. Every LLM call resolves its model through the tenant model
  waterfall in `agentflow_core/tenant_models/tenant_llm_service.py` (explicit choice -> tenant Default model -> cheapest enabled
  model with the call's required capabilities -> `TenantModelPolicyError`); framework-owned calls use
  `resolve_task_model(task, require_...)`. No temperature defaults; max tokens are named constants beside each task.
- **Execution safety**: a tool that changes data declares `@tool(operation="write", targets=(...))`; one that sends
  data outside the workspace declares `operation="egress"`; `requires=` write/egress member capabilities need at least
  that operation. Results with an untrusted `content_trust` label (and MCP, custom API and sandboxed tool results) mark
  the conversation; afterwards attended write/egress calls wait for a confirmation naming their targets, and egress to
  a target the user did not name, a first-party read did not return, or a directory lookup's `directory_fields` did
  not return is refused. Host write helpers call `require_write_operation`. See `agentflow_core/tools/execution_safety.py`.
- **Tool identity**: a registered code-defined tool is one object for every tenant a process serves, and each tenant's
  catalog row has its own ID. Whatever needs that ID takes a copy, `tool.with_catalog_id(row.id)`; agents, run catalogs
  and tenant tool lists already hold copies. Never bind a tenant's ID to the registered object. `tool.catalog_id` is
  `None` on that object and on any tool whose row is unknown. Scoped rules reference tools by catalog ID, so while a
  caller has rules by ID that restrict tools, a tool without a catalog ID is refused and logged as
  `scoped_runtime.tool_identity_unresolved`.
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
  choice as a typed optional argument and let `agentflow_core/tools/argument_locks.py` handle the lock.
- **Tool result size**: tools return their natural output; never cap, chunk, or cache a result only to fit the
  context window. `agentflow_core/tool_results/result_bounding.py` fits every tool and sub-agent result (native, custom, MCP)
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
| `@agent(...)` | Configure the main agent class | `cls._agent_config` (read by `AgentFactory`), `cls._agent_definition` | Import of `agentflow_core/bundled/agents/main_agent.py` |
| `@sub_agent(..., parents=[MAIN_AGENT_NAME])` | Configure a sub-agent + declare its parent(s) | `cls._agent_config`, `cls._sub_agent_definition` (parents, handoff model, approval, evictability, progress) | Import of `agents/<sub>.py` |
| `@tool(..., auth=..., supports_async=..., cache="never", required_artifacts=..., required_skills=...)` | Register a callable tool definition with explicit auth/async/result-cache contracts and the artifact types and skills it needs (a tool with `required_skills` also depends on `load_skill`). The model-facing description is `description=` or the docstring summary; each parameter's schema description comes from its docstring `Args:` entry or `Annotated[..., Field(description=...)]`. Bundled consumers are declared in `agentflow_core/bundled/agents/tool_defaults.py` | `tool_registry` | Import of `agentflow_core/bundled/tools/**.py` |
| `@artifact(name="...", ...)` in `artifacts/<type>/ARTIFACT.py` | Register an artifact type + its summarizer + its teaching prompt | `_DEFAULTS` + `_SUMMARIZERS` + `_STRICT_TYPES` | Import of the `ARTIFACT.py` during discovery |
| `register_cached_tool(tool_name=..., summarizer=fn)` next to `@artifact` | Wire a tool's result cache to use the sibling artifact summarizer | `_REGISTRY` in `agentflow_core.tools.result_summarizers` | Same import as `@artifact` |
| `@prompt_block(name, agents=...)` | Register a lazy async prompt-block builder | `prompt_block_registry` | Discovery/import of `agentflow_core/bundled/prompts/dynamic/<name>/PROMPT.py` |
| `static_block(name, content, ...)` | Register a static prompt block | Same registry as `@prompt_block` | Import time |
| `@entity_resolver(system)` | Resolve `@mentions` from a given system to LLM context | `_resolvers[system]` | Import of `agentflow_core/mention_resolvers/*.py` |
| `system_kb(id, name, agents=[...], ...)` | Declare a knowledge base that syncs to every tenant DB | `SYSTEM_KB_SPECS` (framework-wide; `load_tenant_system_kb_specs` adds the tenant's `KB.yaml` template specs) → synced during `bootstrap_tenant()` | Import of the declaring module |
| `load_artifact_defaults()` / `register_default(...)` | Scan `artifacts/<type>/ARTIFACT.py` and upsert into the tenant `artifacts` table during bootstrap | in-memory defaults list → tenant `artifacts` table during bootstrap | Import of `agentflow_core/artifacts/defaults.py` |

Startup sequence: Phase 1 (tenant-agnostic) imports agent classes → tool modules → prompt/content modules → skills scan; Phase 2 (tenant-specific) runs `bootstrap_tenant()` to upsert agents / relationships / KBs into the tenant DB. Adding a new file under `tools/` or `prompts/` is auto-discovered — no manual import needed.

Tool definitions never declare consuming agents. `agentflow_core/bundled/agents/tool_defaults.py` owns bundled initial assignments, and
tenant convergence owns only `agent_tools.assignment_source = 'system_default'`. User choices are durable per tool,
so later seed/sync runs preserve those rows while adding new defaults that have no user decision. Persistent tool
availability is read from active `agent_tools` rows; authorized run-only Standard tools are resolved
from the run capability/resource context in an isolated catalog and revalidated at dispatch.
The `tools.source` column (the API's `kind`) is exactly `system`, `mcp_server`, `toolkit`, or `custom`; the API's
`source` is `system` for bundled tools and `custom` otherwise, and the UI labels `system` as **Standard**. A tool is
used in runs only while `tools.available` is true and `tools.archived_at` is null (archived rows stay so history
resolves). Tool routes live in `agentflow_core/app/endpoints/tools.py` (`/tools`, `/agents/{agent_id}/tools`). `agentflow_core/tools/catalog.py` separately lists the
small recommended set preselected by new-agent and new-sub-agent creation UIs. That recommendation is not a tool type
or eligibility rule. The submitted user selection owns optional tools; required tools are derived from agent capabilities.
Flag-only internal capabilities are not tool-catalog entries or `agent_tools` assignments; they are resolved internally and gated only by
their agent capability setting. API `tool_count` fields count active direct assignments only, excluding flag-only
capabilities and related sub-agents. Resources converge their required tools: KBs require `read_kb_document` and
`retrieval`, skills require `load_skill` plus declared skill tool requirements, artifacts require
`load_artifact_spec`, and any assigned MCP-server tool requires `list_mcp_resources` and `read_mcp_resource`.
Tool, skill, artifact and KB selections are roots of one dependency graph (`agentflow_core/runtime_resources/dependencies.py`):
tools include the artifact types they produce and the skills that teach them (`@tool(required_artifacts=...,
required_skills=...)`), skills include their `required_tools`, `required_artifacts:` and `required_skills:` frontmatter,
and artifacts include their `@artifact(required_tools=...,
required_skills=...)`. The same graph drives assignment convergence, runtime tool/skill/artifact catalogs, loaders,
Prompt Builder and Agent Lab (see `docs/agent-resource-dependencies.md`). `agentflow_core/agent_tool_requirements.py`
also manages baseline conversation/attachment/mention tools for every agent, parent controls for agents with active
children, and `message_parent` for agents with active parents. Required grants carry `_managed_by_tool_requirement`
and `_required_by` in assignment config; derived agentflow_core/bundled/skills/artifacts are never persisted. Removing the final requirement
cleans up only managed grants and restores any earlier opt-out. Individual and global tool disable operations reject
active requirements with HTTP 409.

## Extension Layout (Content Primitives)
| Kind | Folder | Canonical file | Discovery |
|---|---|---|---|
| Prompt block (static) | `agentflow_core/bundled/prompts/static/<name>/` | `PROMPT.md` (YAML frontmatter + markdown body) | Auto at startup |
| Prompt block (dynamic) | `agentflow_core/bundled/prompts/dynamic/<name>/` | `PROMPT.py` (`@prompt_block` async func, folder name used by default) | Auto at startup |
| Artifact type | `artifacts/<type>/` | `ARTIFACT.py` with `@artifact` | Auto-discovered, then synced per tenant at bootstrap |
| Skill | `skills/<name>/` | `SKILL.md` or tenant-rendered `SKILL.md.j2` | Auto at startup |
| Code-managed KB | `knowledge_bases/<name>/` | `KB.yaml` | Synced per tenant at bootstrap |
| Entity resolver | `entity_resolvers/*.py` | functions with `@entity_resolver(system)` | Auto at startup |
| Tool | `tools/<domain>/*.py` | functions with `@tool(auth=..., supports_async=...)`; consumers live in agent manifests/DB assignments | Auto at startup |
| Connection provider | `connection_providers/<provider_id>/` | `provider.py` (`PROVIDER` connection manifest) + `tools.py` (`@tool(requires=[Connection(...)])`); copy `_template/` | Loaded before tool discovery when listed in `AGENTFLOW_CONNECTION_PROVIDERS`; its client settings are required |

Folder name is the canonical identifier. Numeric prefixes on prompt folders (`10-soul/`, `20-role/`) set explicit render order — stripped from the canonical name. Underscore-prefixed folders such as `_template/` in `prompts/`, `artifacts/`, `skills/`, and `knowledge_bases/` are copy-starting-points and are skipped by discovery; `examples/hello_extension/` is a complete runnable extension. Skills support optional kebab-case `tags`; `agentflow_core/bundled/skills/brand/SKILL.md.j2` is rendered per tenant from the structured brand profile and tenant brand assets.

**External content**: set `AGENTFLOW_BASE_CONTENT_PATHS=/path/to/base_content` for installation base content. A configured `AgentFlowExtension` owns its additive `content_root`; each root may contain `prompts/`, `skills/`, `artifacts/`, `knowledge_bases/`, `mentions/`, and `entity_resolvers/` subdirectories; a content root that contains `context/resolvers/` fails at startup. For named content (prompts, skills, artifacts, KB templates, mention definitions), base content loads before framework built-ins and can replace generic defaults by using the same names. Bundled content packs under `content_packs/` then load their prompt blocks, mention definitions, and entity resolvers generically unless `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=false`. Extension content loads last; entries whose names collide with base/framework/pack content are skipped with a WARN log (first-wins). Distinct filesystem extension sources sharing a prompt, artifact, skill, KB-template or mention name fail discovery; re-imports of the same source remain idempotent. Entity resolvers are imported for decorator side effects and duplicate resolver systems remain invalid.

**Prompt block APIs**: the tenant-admin library is `/api/v1/prompt-blocks/{prompt_block_id}` (CRUD plus `impact`,
`revert`, `preview`, `invalidate-cache`); an agent's ordered composition is `GET`/`PUT
/api/v1/agents/{agent_id}/prompt-blocks` (`prompt_block_ids`, `expected_revision`), previewed with
`POST /api/v1/agents/{agent_id}/prompt-blocks/preview`.

**Agent APIs**: `/api/v1/agents` holds every agent, root and sub-agent (`GET`, `POST`, `GET/PATCH/DELETE
/agents/{agent_id}`), with the configuration in the detail model. `GET /agents/new-agent-template`
(`agentflow_core/agents/new_agent_template.py`) is what `POST /agents` applies to each omitted per-type id list and the one
source of every catalog's `default_for_new_agent`. Sub-agent links are `GET /agents/{agent_id}/sub-agents` and
`PUT/DELETE /agents/{agent_id}/sub-agents/{sub_agent_id}`. `agents.available` is the workspace switch: an unavailable
agent is not chatted with, run, delegated to, or assignable as a sub-agent; MainAgent is always available.

**Company context**: `agentflow_core/bundled/prompts/dynamic/company_context/PROMPT.py` is a configurable, session-cached block (in MainAgent's default composition through its `agents=` target; user-created agents can add it) that injects HTML-escaped brand settings company name, website, and overview as `<company_context>`. Rich brand details stay in the managed `brand` skill and are loaded on demand with `load_skill("brand")`; the skill does not repeat the name, website, or overview.

**Response personalization**: response shaping is agent-owned — the `agents.voice` / `agents.style` / `agents.verbosity` columns are the single source, rendered for every agent by its `<response_preferences>` system block and overridable per call (chat request fields or the sub-agent tool schema, both merged into `RuntimeContext.agent_response_preferences`). User settings carry identity context only: `settings.personalization` hydrates the direct-only `<current_user>` block with About You fields (`aboutUser`, `nickname`, `role`, and `location`). Delegated children do not inherit that personalization; parents must pass any relevant facts explicitly. The settings PATCH rejects `voice` / `style` / `verbosity` / `customInstructions`. Prompt text is blocks-only: agent and sub-agent mutation requests reject the retired `system_prompt` / `custom_instructions` fields, and custom text must be represented by a Prompt Builder block.

**External API keys**: non-LLM provider keys (Perplexity, Exa, Parallel, NewsAPI, X bearer token, Reddit, TheirStack, TechnologyChecker, OpenCorporates, YouTube, Alpaca) and custom API keys are workspace connections (`agentflow_core/connections/workspace_keys.py`): the workspace's own saved key, or a `platform` connection referring to the deployment's `*_API_KEY` env vars, which tenant bootstrap adds while the deployment configures that key. A tool uses only the provider's default connection; there is no implicit env fallback. Code tools declare `requires=[Connection("youtube", capabilities=[...], owner="workspace")]` (or `Connection(capabilities=["web_search"], owner="workspace")`) and read `runtime.connections.api_key(...)`; a missing key is a `CONFIGURATION_ERROR` naming the integration. Trusted extension code may read a key directly with `agentflow_core.extensions.api.integrations.resolve_external_api_key`. Admins manage keys through `/api/v1/integrations`; `/api/v1/llm/config` reports `provider_type="external"` and the internal resolve-key route reads the same store. `search_web` uses the tenant's selected web search provider (`/api/v1/tenant/web-search-provider`), else its only provider whose default connection is a saved workspace key, else the deployment default `WEB_SEARCH_PROVIDER`, else the only provider whose default connection is a platform-key connection; the chosen provider's default connection supplies the key.

**Runtime skill loading**: `agentflow_core/bundled/tools/internal/load_skill.py` is globally registered, but it requires an agent execution context and only reads skills assigned to that agent via the DB catalog, using the exact skill names exposed in `<available_skills>` and preventing cross-agent skill probing through unassigned names or IDs.

**Inspect an agent's full catalog**: `uv run python agentflow_core/scripts/inspect_agent.py MainAgent` or `GET /api/v1/agents/{agent_id}/manifest`.

## Key Files
| Path | Purpose |
|------|---------|
| `main.py` | Entry point (thin shim, imports from `agentflow_core/app/asgi.py`) |
| `agentflow_core/app/asgi.py` | Actual FastAPI app: CORS, middleware, router mounting |
| `agentflow_core/app/endpoints/prompt_blocks.py` | Tenant-admin prompt block CRUD, preview, and cache invalidation |
| `agentflow_core/app/endpoints/agents.py` | Agent collection, detail/update/delete, new-agent template, sub-agent links |
| `agentflow_core/app/endpoints/brand_profile.py` | Tenant brand profile CRUD/regeneration that renders the managed `brand` skill |
| `agentflow_core/app/endpoints/tenant_settings.py` | Tenant-level brand asset URLs consumed by the brand skill and KB templates |
| `agentflow_core/app/endpoints/document_viewer.py` | Canonical document viewer for KB documents and uploaded attachments |
| `agentflow_core/app/endpoints/artifact_action_routes.py` | Specialized artifact action routes (podcast_episode) |
| `agentflow_core/app/mcp_server/` | Agent-as-MCP-server (`/mcp/x/{public_id}`, gated by `AGENT_MCP_SERVER_ENABLED`); read tools plus opt-in `ask_agent` run as the user via their stored upstream session (`delegation.py`); AgentFlow is the OAuth server (`oauth/`), the configured OIDC provider only the upstream login ([settings](authentication.md#agent-mcp-sign-in)) |
| `agentflow_core/decision_requests/` | Personal inbox service and contracts for REST and MCP. Only external requests live in `decision_requests`. Chat answers go through `agents/nonblocking_questions.py`. |
| `agentflow_core/app/mcp_server/inbox/` | Inbox tools and packaged card at `/mcp/inbox`. Requires both `DECISION_INBOX_ENABLED` and `AGENT_MCP_SERVER_ENABLED` and a grant for this resource. |
| `agentflow_core/agents/artifact_follow_up.py` | Hidden root-agent follow-up trigger for `EventAction(triggers_follow_up=True)` |
| `agentflow_core/artifacts/html_safety.py` | Sandbox-contract validation for `html_canvas` / `motion_html_canvas` artifacts |
| `agentflow_core/agents/root_agent_follow_up_service.py` | Shared root-agent follow-up helper (deterministic seed, idempotent re-run) |
| `agentflow_core/bundled/agents/__init__.py` | Discovery and factory registration of bundled agents |
| `agentflow_core/bootstrap/startup.py` | Application startup and tenant pre-warm orchestration |
| `agentflow_core/bootstrap/tenant_bootstrap.py` | Tenant system-data convergence |
| `agentflow_core/agents/agent.py` | Base Agent class |
| `agentflow_core/agents/turn_steps.py` | `TurnSteps`: observe or replace a turn's model call, tool dispatch and final transcript write through `Agent(turn_steps=...)` (extensions import it from `agentflow_core.extensions.api.agents`); tests use `tests/fixtures/turn_steps.py` instead of patching agent internals |
| `agentflow_core/models/executable.py` | Executable ABC (base for agents + tools) |
| `agentflow_core/decorators/tool.py` | @tool decorator |
| `agentflow_core/decorators/sub_agent.py` | @sub_agent decorator |
| `agentflow_core/bundled/tools/internal/load_skill.py` | Runtime skill loader scoped to the calling agent's assigned skill catalog |
| `agentflow_core/security/redaction.py` | Shared redaction helpers for tool errors and external diagnostics |
| `agentflow_core/personalization.py` | Voice/style/verbosity option catalogs + validators (agent-owned response shaping) and the aboutUser user-settings shape |
| `agentflow_core/connections/workspace_keys.py` | Workspace API-key connections: saved keys, platform-key references, status and resolution |
| `agentflow_core/knowledge/knowledge_base.py` | Core KB implementation |
| `agentflow_core/knowledge/access_policy.py` | Shared KB read policy (tenant admin, public KBs, owner-created KBs) |
| `agentflow_core/database/postgresql.py` | PostgreSQL layer |
| `agentflow_core/database/connection.py` | Multi-tenant DB cache + canonical session acquisition (`get_async_session()` / `tenant_context()`) — request handlers and workers go through here |
| `agentflow_core/llm/litellm_service.py` | Multi-provider LLM abstraction |
| `agentflow_core/llm/http_client.py` | Shared LiteLLM HTTP client, provider prewarm, stale-client healing, and shutdown-safe cancellation/draining |
| `agentflow_core/prompts/block_registry.py` | Prompt block registry, decorators, cache behavior, and metadata |
| `agentflow_core/prompts/runtime_blocks.py` | Prompt block placement into system/user messages and reminders |
| `agentflow_core/config/settings.py` | Centralized configuration |
| `agentflow_core/app/router_catalog.py` | Built-in routers and the order ASGI mounts them in |
| `pyproject.toml` | Ruff + pytest configuration |
| `.pre-commit-config.yaml` | Pre-commit hooks (ruff, bandit, detect-private-key) |
| `docker-compose.yml` | Services: API, Redis, PostgreSQL, Nginx, DataDog |

Delegated agents use their own saved model and reasoning configuration through the same tenant model resolution as
direct runs. Delegation tool arguments and approval edits cannot select a model or reasoning effort. Agent settings
have one model/reasoning pair; there is no separate delegation lock. Deliberate internal execution, such as Model
Council member calls, can still supply an explicit model through the Python execution API.
