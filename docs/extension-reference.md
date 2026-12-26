# Extension reference

New to AgentFlow? [Build and check your first extension](extending.md).

Build your agents, tools, prompts, skills, and knowledge bases in an **extension**: a Python package that names an
`AgentFlowExtension` descriptor and is loaded by module path from `AGENTFLOW_EXTENSION_MODULES`. Fork AgentFlow Core
only to contribute to the framework itself; product, customer, and deployment content belongs in an extension.

An extension contributes two kinds of things:

- **Code**, registered by the descriptor's `setup(af)` callback: agent classes, `@tool` functions, default tool
  assignments, auth and integration providers, API routers, scheduled jobs.
- **Content**, read from the descriptor's `content_root`, one folder per item, in the same layout Core uses for its
  built-ins:

```
content/prompts/static/<name>/PROMPT.md      # static prompt block (markdown + YAML frontmatter)
content/prompts/dynamic/<name>/PROMPT.py     # dynamic prompt block (@prompt_block async fn)
content/artifacts/<type>/ARTIFACT.py         # structured output the LLM emits (@artifact fn)
content/skills/<name>/SKILL.md               # on-demand playbook loaded by the agent
content/knowledge_bases/<name>/KB.yaml       # code-managed KB template or seed recipe
content/eval_question_sets/<name>.json       # read-only, extension-shipped eval questions and expected answers
```

Folder name = canonical identifier. Template folders (`agentflow_core/bundled/prompts/static/_template/`, `agentflow_core/bundled/prompts/dynamic/_template/`,
`agentflow_core/bundled/artifacts/_template/`, `agentflow_core/bundled/skills/_template/`, `agentflow_core/bundled/knowledge_bases/_template/`) in Core are copy-starting-points, and
`scripts/new_content.py` scaffolds artifacts, prompts, skills, and KB templates from them.

## Registration groups

Use `setup=setup` on the descriptor to receive an `AgentFlowAPI` instance. Write a synchronous
`def setup(af: AgentFlowAPI) -> None` and import both `AgentFlowAPI` and `AgentFlowExtension` from
`agentflow_core.extensions`. Choose one callback. Supplying both `setup` and `register` raises
`InvalidExtensionError`. Content-only extensions still work without either callback.

The methods below expose the existing functions with their original arguments. The one convenience
is `af.agents.add`. Its optional keyword `tools` calls `register_agent_tool_defaults` after registering
the agent. If that call fails, the implementation remains registered, just as it would with separate
calls. Keep using decorators for code definitions and `content_root` for packaged files.

All paths in the right column are relative to `agentflow_core.extensions`.

| Setup call | Public registration function |
| --- | --- |
| `af.agents.add` | `api.agents.AgentFactory.register_implementation` |
| `af.agents.tool_defaults` | `register_agent_tool_defaults` |
| `af.agents.artifact_defaults` | `register_agent_artifact_defaults` |
| `af.agents.relationship_defaults` | `register_agent_relationship_defaults` |
| `af.tools.client` | `register_client` |
| `af.tools.cached` | `api.tools.register_cached_tool` |
| `af.tools.runtime_policy` | `register_tool_runtime_policy` |
| `af.routes.add` | `register_api_router` |
| `af.auth.admin_provider` | `register_admin_auth_provider` |
| `af.auth.machine_provider` | `register_machine_auth_provider` |
| `af.auth.runtime_provider` | `register_runtime_auth_provider` |
| `af.auth.request_user_profile` | `register_request_user_profile_provider` |
| `af.scopes.directory` | `register_scope_directory_provider` |
| `af.scopes.resolver` | `register_scope_resolver` |
| `af.scopes.tenant_mapping` | `register_tenant_mapping_provider` |
| `af.settings.section` | `register_settings_section` |
| `af.mentions.definitions` | `api.mentions.register_mention_definitions` |
| `af.mentions.provider` | `api.mentions.register_mention_provider` |
| `af.mentions.placeholder_provider` | `api.mentions.register_placeholder_mention_provider` |
| `af.integrations.manifest` | `register_integration_manifest` |
| `af.integrations.manifest_bindings` | `register_integration_manifest_bindings` |
| `af.integrations.probe` | `register_integration_probe` |
| `af.integrations.native_provisioner` | `register_native_integration_provisioner` |
| `af.integrations.shared_provider` | `register_shared_integration_provider` |
| `af.integrations.shared_requirement` | `api.integrations.register_shared_integration_requirement` |
| `af.integrations.availability_resolver` | `api.integrations.register_integration_availability_resolver` |
| `af.policies.catalog_exposure` | `register_catalog_exposure_policy` |
| `af.policies.resource` | `register_resource_policy` |
| `af.policies.platform_model` | `register_platform_model_policy` |
| `af.policies.public_fetch` | `register_public_fetch_policy` |
| `af.budgets.guardrail_identity_contributor` | `register_budget_guardrail_identity_contributor` |
| `af.budgets.policy_template_default` | `register_budget_policy_template_default` |
| `af.budgets.scoped_cache_coverage` | `register_scoped_cache_coverage` |
| `af.budgets.primary_context_provider` | `register_budget_primary_context_provider` |
| `af.budgets.reporting_entitlement_provider` | `register_budget_reporting_entitlement_provider` |
| `af.budgets.reporting_subject_label_provider` | `register_budget_reporting_subject_label_provider` |
| `af.budgets.scoped_definition_validator` | `register_scoped_budget_definition_validator` |
| `af.budgets.scoped_funding_resolver` | `register_scoped_budget_funding_resolver` |
| `af.lifecycle.readiness_check` | `register_readiness_check` |
| `af.lifecycle.scheduled_job` | `register_scheduled_job` |
| `af.lifecycle.shutdown_hook` | `register_shutdown_hook` |
| `af.events.workflow_provider` | `register_workflow_event_provider` |
| `af.events.streaming_tags` | `register_streaming_tags` |
| `af.evals.environment` | `register_eval_environment` |
| `af.slack.action` | `api.slack.register_slack_action` |

## Supported Python imports

Use `agentflow_core.extensions` for installation descriptors and registrations, including the admin/machine/runtime auth,
scope directory, scope resolver and tenant mapping providers and their contracts (`AuthProvider`, `AuthPrincipal`,
`ScopeRef`, `ScopePath`, `ScopeOption`, `TenantMapping`). `agentflow_core.plugins` is the host's provider registry and is
not a public import root, so an exceptions-file entry for it is stale once a package imports these names from
`agentflow_core.extensions`. The authoring API groups the contracts used in extension code by capability.

Check that a package uses only these imports with the default-deny checker Core ships (CI runs it on
`examples/hello_extension`). Record any reviewed private host dependency in an exceptions file; stale entries fail:

```bash
python -m agentflow_core.extensions.check_imports my_extension --exceptions core-import-boundary.json
```

| Import path | Contracts |
| --- | --- |
| `agentflow_core.extensions.api.agents` | Agent classes, decorators, implementation registration, `TurnSteps`, and `EventType` |
| `agentflow_core.extensions.api.attachments` | Current-tenant attachment metadata, file resolution, byte parsing and byte storage; `FileType` |
| `agentflow_core.extensions.api.evals` | Evaluation environment name and business-egress guard |
| `agentflow_core.extensions.api.host` | Read-only host environment, concurrency limit and integration-gating configuration |
| `agentflow_core.extensions.api.tools` | Tool decorator, runtime context, progress, approval declaration, result caching, streaming registered client dependencies, read-only request context, request-local cache and the verified personal-account subject |
| `agentflow_core.extensions.api.mentions` | Mention definitions, search and hydration providers, and entity resolvers |
| `agentflow_core.extensions.api.prompts` | Prompt block builders, context and cache behavior |
| `agentflow_core.extensions.api.artifacts` | Current-tenant artifact catalog reads, declaration, actions and progress phrases |
| `agentflow_core.extensions.api.testing` | [Check an extension without a database](#test-an-extension-without-a-database) and inspect its declarations |
| `agentflow_core.extensions.api.slack` | Code-owned message button handlers on the signed Slack transport |
| `agentflow_core.extensions.api.diagnostics` | Enhanced logger, redaction, read-only execution correlation, safe metrics and spans |
| `agentflow_core.app.extension_artifacts` | Artifact HTTP responses, reviewed action execution, claim release and outcome handling |
| `agentflow_core.app.extension_api` | FastAPI principal dependencies, machine-scope checks, signed request context, authorized attachment reads and root agent lookup |
| `agentflow_core.extensions.api.llm` | Model options, provider capabilities, schema validation, local token estimation, tenant/task model policy resolution and model dispatch |
| `agentflow_core.extensions.api.validation` | Email address schema and exact string, integer-range and timezone-aware timestamp validators |
| `agentflow_core.extensions.api.integrations` | Requester-scoped availability and shared grants, exact manifest reads and external API-key resolution for trusted code |
| `agentflow_core.extensions.api.persistence` | Current tenant, explicit tenant context and tenant-scoped SQLAlchemy sessions |

Code-defined installation tools and providers read the current principal, tenant, user, agent and conversation through `agentflow_core.extensions.api.tools`. Its `get_bearer_token` is for trusted installation code forwarding the current request, and does not expose saved integration credentials or make bearer-authenticated calls eligible for background execution. Saved custom tools use host-managed authenticated requests. Trusted code-defined integration adapters may resolve external API keys through `agentflow_core.extensions.api.integrations`; this does not grant saved sandbox code raw credential access. `ensure_request_cache` shares data only within the current request.

Artifact `get_artifact(id_or_name, ...)` and `list_artifacts(...)` acquire their tenant database internally and preserve catalog/agent/invocation authority. Installation authors do not acquire a database merely to pass it back into these catalog reads.

Use `async with get_async_session() as session, session.begin():` for a transaction. The session uses the active tenant and the caller owns the transaction boundary.

Version 2 includes the registration groups and the capability modules above. Set a literal `api_version=2` on a descriptor to declare the version it was written for. The descriptor defaults to version 2. Public renames and removals require a new API version and documented consumer migration. The API snapshot (`verification/extension_api_v1.json`, `api_version` 2) records public symbol kinds and parameter shapes; the `LAYER-3/api-snapshot` rule (`make rules`, in CI) fails on any drift, and `python scripts/check_extension_api.py --update` refuses a breaking change unless `EXTENSION_API_VERSION` was bumped. The `LAYER-3/public-imports` rule requires Python in `examples/` and in these docs to import only the public roots. The example below imports its declarations from these modules. Consumer packages can adopt them with a Core pin that includes the authoring API.

The [extension API notes](extension-api.md) record additive authoring exports, package adoption requirements,
and the distinction between curated authoring contracts and explicitly qualified advanced host-service imports.

### Slack message buttons

Register an async handler with `af.slack.action(action_id, handler)` in the extension's `setup(af)` callback. The exact
ID must be a lowercase name of at most 255 characters; `slack_regenerate` is reserved.
Use a namespace such as `example.choose` in the Slack button's `action_id`.

The handler receives a `SlackActionContext` after the host verifies the installation,
requesting user's access, existing bot-owned thread and message author. Its `action`
retains the original click timestamp and opaque button value. The extension must
validate the value against its persisted record before applying domain changes.
HTTP callbacks and Socket Mode use the existing durable Slack job path.
The Socket Mode entrypoint loads configured extensions before opening listeners.

Return `None` after handling the action, or return a prompt to continue the bound
agent conversation. Retries use the same runtime message identity. Handlers must
make their own state changes idempotent and preserve original click ordering;
remote Slack delivery is not an exactly-once transaction with domain storage.

### An explicit base prompt for one invocation

For an extension-owned workflow such as email drafting, pass a trusted base prompt
to `agent.run(..., request_context=context)`. Import both types from the agent
authoring API.

```python
from agentflow_core.extensions.api.agents import AgentInvocationMode, RuntimeContext

context = RuntimeContext(
    agent_invocation_mode=AgentInvocationMode.DIRECT,
    system_prompt_override="Draft the requested email using the supplied thread.",
    memory_enabled=False,
)
```

The override replaces the static base for this invocation. The runtime still
adds its invocation overlay, agent response preferences, and applicable context.
An ordinary programmatic context renders its prompt for this run. Delegated
children render their own base. Persisted chat prompt composition belongs to
Prompt Builder and chat preparation.

## Walkthrough: the hello extension

[`examples/hello_extension/`](../examples/hello_extension/) is a complete, runnable extension. It is exactly what
`agentflow extension new hello --skill --artifact --kb --no-input --agent-id ed477293-5999-46eb-b650-d900103c595d`
generates, plus a few example additions:

```
examples/hello_extension/
  pyproject.toml, README.md, Dockerfile, .github/   # generated packaging, CI and container build
  conftest.py                                       # addition: imports the source tree in Core's test suite
  tests/test_extension.py                           # generated offline checks
  tests/test_example_additions.py                   # addition: checks the additions
  hello_extension/
    extension.py                                    # the descriptor AgentFlow loads
    agents.py                                       # HelloAgent, a sub-agent of MainAgent
    tools.py                                        # the hello_greet tool
    greetings.py                                    # addition: the pick_greeting tool
    api.py                                          # addition: authenticated extension route
    content/prompts/static/hello_role/PROMPT.md     # HelloAgent's role prompt block
    content/prompts/static/greeting_languages/PROMPT.md  # addition: when to use pick_greeting
    content/skills/hello-greeting/SKILL.md          # an on-demand playbook for formal greetings
    content/skills/greeting-etiquette/SKILL.md      # addition: formal greetings in other languages
    content/artifacts/hello_card/                   # artifact definition, packaged view and preview data
    content/artifacts/greeting_card/                # addition: a card that shows the greeting's language
    content/knowledge_bases/hello_docs/KB.yaml      # a KB template tenant admins can create from
```

A line added to a generated file ends with an `# example addition` comment. Longer additions sit between
`example addition: begin` and `example addition: end` comments, and the example's README lists every added file.
`tests/component/test_extension_scaffold.py` generates a fresh scaffold with the same command and fails on any other
difference, so the example always shows what `agentflow extension new` produces today.

`extension.py` is the whole composition boundary:

```python
from pathlib import Path

from agentflow_core.extensions import (
    AgentFlowAPI,
    AgentFlowExtension,
    ExtensionApiRouterMount,  # example addition
)


def setup(af: AgentFlowAPI) -> None:
    from hello_extension.agents import AGENT_NAME, Greeter
    from hello_extension.api import router  # example addition
    from hello_extension.greetings import PICK_GREETING  # example addition
    from hello_extension.tools import TOOL_NAME

    af.agents.add(AGENT_NAME, Greeter, tools=[TOOL_NAME, "load_skill", "retrieval"])
    af.agents.tool_defaults(AGENT_NAME, [PICK_GREETING])  # example addition
    af.routes.add("hello.api", router, mount=ExtensionApiRouterMount.API_V1)  # example addition


extension = AgentFlowExtension(
    id="hello-extension",
    version="0.1.0",
    setup=setup,
    content_root=Path(__file__).resolve().parent / "content",
)
```

Run it against the local stack from the [README quick start](../README.md#quick-start). On the host:

```bash
export PYTHONPATH="$PWD/examples/hello_extension"
export AGENTFLOW_EXTENSION_MODULES=hello_extension.extension
# Optional: omit bundled agent discovery when the extension registers every required implementation.
# export AGENTFLOW_AGENT_PACKAGES=
uv run python -m agentflow_core.bootstrap.check_extensions
make db-migrate            # migrations plus the catalog sync, which now includes HelloAgent
uv run python -m uvicorn agentflow_core.main:app --port 8000 --log-config agentflow_core/config/uvicorn_logging.json
```

The check runs the configured registration callbacks and content discovery without starting the server or
pre-warming a tenant. Run it in extension CI with the same configuration as startup. Each extension summary
counts discovered items and lists declarations Core ignored. Exit code 1 means at least one item was unused.
Exit code 2 means loading failed. A skill marked **Replaced** keeps the earlier definition and does not fail
the check. Existing conflicts between separate extension roots still fail loading.

With Docker Compose, mount the package into the API container and set the same two variables in `.env`
(`PYTHONPATH` must name the path inside the container).

With `make local`, put them in `.env.local` instead (`PYTHONPATH=examples/hello_extension`, relative to the checkout);
`make local` ignores `AGENTFLOW_EXTENSION_MODULES` and `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED` from your shell.

HelloAgent is now in the catalog with `hello_greet`, `pick_greeting`, both skills and both prompt blocks assigned,
and MainAgent can delegate to it. Chat with it directly as in [Send Your First Chat](../README.md#send-your-first-chat):

```bash
AGENT_ID=$(curl -s "$BASE/api/v1/agents" | jq -r '.[] | select(.name == "HelloAgent") | .id')
curl -N -X POST "$BASE/api/v1/agents/$AGENT_ID/chat" -H 'Content-Type: application/json' \
  -d '{"message": "Greet Ada in French.", "message_id": "hello-1"}'
```

The `end` event's `content.result` is `Bonjour, Ada!`, produced by a `pick_greeting` call.
`tests/integration/test_hello_extension_example.py` runs the catalog sync with this extension against a fresh
tenant database and checks every assignment.

## Walkthrough: Region and Plant

The [Northwind example](../examples/northwind_extension/README.md) shows how to list Regions, authorize
entry into a Plant and keep conversation reads and personal memory within the selected Plant.

## Adding an agent

An agent is a class decorated with `@agent` (a root agent a user chats with) or `@sub_agent` (a worker that one or
more parent agents delegate to; sub-agents can also be chat roots). Core registers its built-in agents from
`agentflow_core/bundled/agents/`. The [Hello example](#walkthrough-the-hello-extension) declares its sub-agent in `agents.py` and registers
it with `af.agents.add` in `setup(af)`.

```python
from agentflow_core.extensions.api.agents import MAIN_AGENT_NAME, SubAgent, sub_agent

AGENT_NAME = "HelloAgent"


@sub_agent(
    agent_id="ed477293-5999-46eb-b650-d900103c595d",
    name=AGENT_NAME,
    label="Hello",
    icon="chat",
    parents=[MAIN_AGENT_NAME],
    description="Greet a visitor by name. Delegate requests for a personal greeting here.",
    verbosity="low",  # example addition
)
class Greeter(SubAgent):
    """Welcome a visitor."""
```

What each piece does:

- **Identity.** `name` is the catalog key that prompt blocks, skills, KB templates, and tool defaults refer to.
  `agent_id` is the agent's id in every tenant database, so it must be stable. `description` is what a parent agent
  reads when deciding to delegate.
- **Instructions.** Agents carry no prompt text in code. Give the agent its role with a prompt block whose
  frontmatter targets it (`agents: [HelloAgent]`); it also receives the shared Core blocks.
- **Tools.** The `tools` argument to `af.agents.add` assigns tools when a tenant's catalog converges. The framework adds the
  tools an agent's resources require (for example `load_skill` once a skill is assigned).
- **Skills and knowledge bases.** A skill whose frontmatter lists the agent in `agents:` is assigned to it, and so
  is a knowledge base created from a KB template that lists it.
- **Relationships.** `parents=` creates the delegation edges. `register_agent_relationship_defaults` adds or
  excludes edges for an installation (see
  [Installation-owned system-agent relationships](#installation-owned-system-agent-relationships)).
- **Model settings.** `llm_config`, `voice`, `style`, and `verbosity` set the agent's defaults; tenant admins can
  override response preferences per agent. The Hello example adds `verbosity="low"`.

Tenants receive the agent the next time their catalog converges: at startup for pre-warmed tenants, on first use,
or through `make db-migrate` / `agentflow_core/scripts/sync_system_catalog.py`. `uv run python agentflow_core/scripts/inspect_agent.py HelloAgent` lists its prompt blocks without a database;
`GET /api/v1/agents/{agent_id}/manifest` shows the full assigned catalog of a running server.

The sections below show each content kind using Core's own folders (`prompts/`, `skills/`, ...). In an extension the
same folders live under `content_root`.

---

## Adding a static prompt block

Drop a folder in `agentflow_core/bundled/prompts/static/` with a `PROMPT.md` inside:

```
agentflow_core/bundled/prompts/static/fiscal_year/PROMPT.md
```

```markdown
---
agents: [MainAgent]          # optional — omit for "all agents"
category: context            # core | capabilities | context
description: Fiscal calendar reference for MainAgent
---
Our fiscal year starts February 1.
Q1 = Feb–Apr, Q2 = May–Jul, Q3 = Aug–Oct, Q4 = Nov–Jan.
```

That's it. At startup, discovery registers the block. `uv run python agentflow_core/scripts/inspect_agent.py MainAgent` shows it. To pin render order (when it matters — e.g. identity blocks go before instructions), give the folder a numeric prefix, such as `15-fiscal_year`, under `agentflow_core/bundled/prompts/static/`. The number is stripped from the name but sets the `order` field.

Tenant admins manage the prompt block library through `/api/v1/prompt-blocks/{prompt_block_id}` (CRUD plus
`impact`, `revert`, `preview`, `invalidate-cache`). An agent's ordered composition is
`GET`/`PUT /api/v1/agents/{agent_id}/prompt-blocks`, previewed with `POST /api/v1/agents/{agent_id}/prompt-blocks/preview`.

## Adding a dynamic prompt block

When the block needs code — fetching live data, varying by agent — use a `PROMPT.py`:

```
agentflow_core/bundled/prompts/dynamic/active_deals/PROMPT.py
```

```python
from agentflow_core.extensions.api.prompts import PromptContext, prompt_block


@prompt_block(name="active_deals", agents=["MainAgent"], scope="conversation", ttl=300)
async def render(ctx: PromptContext) -> str:
    user_id = ctx.user_id
    if not user_id:
        return ""
    deals = await _fetch_top_deals(user_id)
    return f"<active_deals>{deals}</active_deals>"


async def _fetch_top_deals(user_id: str) -> str: ...
```

Convention: the decorated function is named `render`, and `name=` matches the folder name. Naming the block explicitly means the decorator still works correctly when the module is imported directly (e.g. in a test) — there's no filesystem-discovery magic to rely on. `scope="conversation"` with `ttl=` caches the builder result per `{tenant, user, agent, block}`; the assembled conversation system prompt is frozen separately on its first request.

Use `ctx.agent_name` for per-agent variation. The initial prompt and later frozen-prompt refreshes supply the same context contract. Core also accepts builders that take only an agent name or no arguments.

## Adding an artifact type

Drop a folder in `artifacts/` with an `ARTIFACT.py`:

```
agentflow_core/bundled/artifacts/schedule_followup/ARTIFACT.py
```

```python
from agentflow_core.extensions.api.artifacts import ArtifactBackendActionRoute, ProgressPhrase, StateAction, artifact


def normalize_cached_result(result):
    return {"items": result["items"]}


@artifact(
    name="schedule_followup",  # must match the folder name
    label="Follow-up",
    description="A reminder to follow up with a recipient.",
    icon="clock",
    agent=["MainAgent"],
    actions={"scheduled": StateAction(timestamp_key="scheduled_at")},
    backend_actions=("send",),
    backend_action_routes={
        "send": ArtifactBackendActionRoute(
            method="POST",
            path="/artifacts/{artifact_id}/schedule-followup/send",
        ),
    },
    server_managed_state_keys=("delivery_id",),
    cache_ref_sources=("get_followup_candidates",),
    cache_ref_normalizer=normalize_cached_result,
    auto_open="on_complete",
    stream_progress=True,
    progress_updates=(
        ProgressPhrase(phase="drafting", status="Drafting the follow-up..."),
        ProgressPhrase(phase="polishing", status="Polishing the final details..."),
    ),
)
def summarize(content):
    """**Follow-up:** `<schedule_followup><when>ISO</when><who>email</who></schedule_followup>`
    To revise: add `id="art_xxx"` attribute.
    """
    return {"when": content.get("when"), "who": content.get("who")}
```

Three facets, one declaration:
- **Decorator kwargs** — type metadata (label, icon, actions, status labels, display mode)
- **Streaming hints** — `stream_progress` emits declared `ProgressPhrase` statuses while generation runs, and `stream_result` controls partial result persistence.
- **Runtime policy** — backend action route metadata, server-managed fields, declared `content_attributes`, LLM authorship and export formats live beside the artifact they govern. New-agent artifact defaults live only in the core template (`agentflow_core/agents/new_agent_template.py`). Only declared XML attributes become artifact content; other tag attributes remain transport metadata. Invalid or duplicate declarations fail discovery.
- **Cached-result sources** — `cache_ref_sources` names the cached tools whose results `<artifact_type ref="cr_..." />` may expand; a cache id from any other tool is fed back to the agent.
- **Cached-result shape** — `cache_ref_normalizer` is an optional synchronous, no-I/O transform from cached tool output to canonical artifact content before `<artifact_type ref="cr_..." />` expansion.
- **Declared content behaviour** — implemented once by the framework:
  - `accepts_attachments=True` makes `attachments` a list of message attachments: entries are validated, `{"art_id": "art_..."}` entries are materialized into files, and conversation uploads named by an entry supply its `file_id`, size and type.
  - `stream_preview_requires=[("subject", "body")]` lists field groups; a streamed draft is previewable once every field of any one group is a non-blank string. Until then it shows no payload, and a draft whose closing tag never arrives is saved (missing optional fields take their schema defaults) only when previewable.
  - `parse_error_message` replaces the generic author feedback when the tag body does not parse.
  - Optional fields with a schema default (for example a recipient that may be blank while composing) belong in `content_schema`, not in code.
- **Type hooks** — only for logic unique to one type; there are three:
  - `authored_content_preparer(content, previous, author)` (async) prepares model-authored content (streamed tags, `update_artifact`) before persistence validation. `previous` is the saved content a revision replaces; `author` is the per-response `AuthoredArtifactContent` (its `conversation_id`, and `resolve_dataset_refs` / `resolve_dataset_ref` for conversation datasets). Raise `AuthoredArtifactValidationError` with author feedback. `content_preparer(content)` stays the persistence-time derivation applied to every write of an owned type.
  - `editable_content_view=EditableContentView(project, restore)` is the projection of saved content the agent reads and edits (`read_artifact`, `update_artifact`) and its restore onto saved content, for content that read-only keys cannot express.
  - `view_definition(content)` (sync) returns an `ArtifactViewDefinition` naming the view-controllable maps and visuals of a saved artifact, or `None`.
- **Teaching prompt** — declare exactly one source, either `spec=`, a sibling `PROMPT.md`, or the summarizer docstring. Multiple sources fail registration. Existing extensions with both Markdown and a docstring should remove the ignored docstring before adopting this version. The `available_artifacts` catalog exposes the description. `load_artifact_spec` returns the selected type’s complete teaching body.
- **Function body** — the summarizer. Called by the streaming middleware and context writer to produce compact dict previews: a non-empty `title` (the chip), facts about the content, and a `preview` key holding a short verbatim excerpt when the artifact has previewable content. On replay the model sees `{"summary": {...}, "preview": ...}`; above 8 KiB the whole dict is replaced by a title-only stub, so keep the excerpt small.

The framework wires the rest: the streaming middleware auto-parses the new XML tag, `GET /api/v1/artifact-types` reflects the new type, the agent's system prompt gets the artifact catalog, and `inspect_agent MainAgent` lists the artifact.

Presentation is agent-owned. `display_mode` selects inline versus panel rendering only after an agent emits an artifact reference, while `auto_open` controls when that presented surface may open. Neither setting presents tool output. A tool that creates or updates durable artifacts returns ordinary JSON with every exact ID it wants the receiving agent to consider, for example `{"artifact_ids": ["art_xxx"]}`; the agent may inspect those artifacts and chooses which references to include in its response.

What stays manual (by design — domain business logic):
- HTTP handler implementation for user-initiated actions remains code-owned; `backend_action_routes` only publishes the route metadata clients use.
- Export formats may be declared only when the core attachment tool already has a materializer for that artifact shape; the declaration is policy, not an arbitrary file-conversion hook.
- Custom frontend components for designs outside the A2MDX catalog.

### Ship an artifact view

A discovered `ARTIFACT.py` can ship two UTF-8 files beside it. See the
[Hello extension greeting card](../examples/hello_extension/hello_extension/content/artifacts/hello_card).

- `VIEW.a2mdx` contains a raw [A2MDX document](custom-artifact-authoring.md#a2mdx-definition) using the basic catalog.
- `EXAMPLE.json` contains one representative JSON object. Use fictional values safe to show in the catalog.
  Match the keys and JSON types produced by the artifact, including any fields added by content preparation.

**Either filename opts in.** Rename unrelated files with those names before upgrading. With neither file, the
existing presentation and streaming settings apply. With both files, Core validates the document and sample
together during discovery. A missing partner or invalid definition stops startup. The view uses complete
payloads (`supports_streaming=false`), and the A2MDX data contract applies to writes alongside code-owned
validation. Keep the teaching prompt in the artifact and have the model emit data only.

Catalog sync writes the view and sample to the system type's `mdx_source` and `example_data`. The catalog previews
the sample. Chat renders the instance's own data with the current type definition. Deploy the new wheel, restart
and run normal tenant catalog sync, then reload the client. Saved instances keep their data and use the new view
on the next type fetch. Keep old payloads compatible or use a new type name for a breaking change. Missing fields
can prevent old previews from rendering. Removing both files clears the packaged design on sync.
Administrators can change availability, which sync preserves. They cannot edit a system type's definition.

Include both files as package data. A `uv_build` wheel includes everything in the package directory. List the
content files in `source-include` so source distributions keep them too, as the
[Hello example](../examples/hello_extension/pyproject.toml) generated by `agentflow extension new` does:

```toml
[tool.uv.build-backend]
module-root = ""
# The wheel includes the entire package. Keep its content in source distributions too.
source-include = [
    "hello_extension/content/prompts/static/*/PROMPT.md",
    "hello_extension/content/skills/*/SKILL.md",
    "hello_extension/content/artifacts/*/ARTIFACT.py",
    "hello_extension/content/artifacts/*/VIEW.a2mdx",
    "hello_extension/content/artifacts/*/EXAMPLE.json",
    "hello_extension/content/knowledge_bases/*/KB.yaml",
]
```

With setuptools, add the files to `[tool.setuptools.package-data]` instead.

Build the wheel and check the installed package before deployment, as in the [Hello README](../examples/hello_extension/README.md#ci-and-docker).


## Publishing a shared evaluation question set

Put scenario JSON under `content/eval_question_sets/` and declare each set in the extension descriptor with an
explicit name and optional eval environment. These sets are shared read-only defaults; user-created sets remain
private to their owner in the tenant database. The environment controls which tools are mocked and its live-tool
allowlist controls unmocked calls; an empty allowlist permits no live tools. New environment registrations should
choose `interaction_mode="generic_v1"`; pure environment-owned simulation and retained legacy session contracts
are described in [eval simulation](eval-simulation.md).

Only standalone questions with expected answers are imported. Multi-turn scenarios are not flattened into unrelated
questions. At run creation, question text, expected answers, and the environment binding are copied into the run's
question rows, so later changes to packaged data do not rewrite existing results. Do not include tenant data in
extension content.

## Adding a skill

Skills are long-form playbooks loaded on demand (not always-injected into the prompt). Same folder pattern:

```
agentflow_core/bundled/skills/qbr-prep/SKILL.md
```

```markdown
---
agents: [MainAgent]
description: How to prepare for a customer QBR
---

# QBR Prep Playbook
...
```

New agents independently select no core skill roots; the default Report output includes report-preparation
through its dependency contract. New-agent skill defaults live only in the core template
(`NEW_AGENT_DEFAULT_SKILL_NAMES` in `agentflow_core/agents/new_agent_template.py`); bundled agents retain their purpose-specific skill assignments. Standard describes
where a skill comes from, not whether it must be assigned.

A skill declares the skills it always needs in `required_skills:` frontmatter, stored on its catalog row:
`html-canvas` and `motion-html-canvas` declare `html-template-registry`, so it is available to any run that
includes them. Required skills are derived from the selected roots, not persisted as extra `agent_skills` rows.
Removing the last canvas root releases the implicit template access; an explicit template assignment remains intact.
The skills API exposes `required_skills` so editors can show what a selection includes. Create, upload and update
accept both `required_skills` and `required_artifacts`; a skill cannot require itself.

`goal-management` is run-only: active goal turns and background goal follow-ups receive the skill and
`load_skill` automatically, even with no saved skills. Ordinary turns do not expose it, including when
an older saved assignment exists. Catalog disablement, runtime policy, and explicit skill allowlists
still apply. The prompt cache includes goal mode so a goal catalog cannot leak into ordinary turns.
Resolving run resources uses one tenant session, three bulk root reads (skills, artifacts, tools), and at most
two bulk dependency-metadata reads plus bulk ownership checks, with no per-resource round trips or assignment writes. See
[the complete artifact dependency audit](agent-resource-dependencies.md) for output ownership and defaults. Ordinary runs omit unsupported producers when a required playbook is missing or disabled, preserving the saved
selection for restoration. Explicit incomplete run scopes and missing active-goal requirements still fail.

The catalog of available skills is injected into the system prompt via the `available_skills` block. When the LLM decides a skill is relevant, it calls `load_skill("qbr-prep")` and receives the full playbook body.

A tool declares the skills that teach it with `@tool(required_skills=(...))`, and such a tool also depends on
`load_skill`. Selecting `planning` includes the `planning` playbook plus
transitive skill companions. The skills API reports these as included by the owning tool rather than saving
extra selections. Their `load_skill` capability and the playbooks’ declared tools converge with the
owning tool. Selecting the skill instead supplies its declared tools through the existing assignment
path. Removing the final independent tool/skill root releases derived access; explicit choices stay.
Managed tool dependencies are not independent skill roots, preventing cycles from re-granting a
policy-disabled or removed skill. Explicit run tool/skill scopes and runtime policy remain limits.
Selecting optional Planning includes its playbook; neither Planning nor its playbook is independently preselected
on new agents.

This is deliberately **not** an inverse index of every skill’s `required_tools`: a tool used in a
specialized workflow does not require every workflow that mentions it. The table below
covers the complete bundled catalog. Canvas/podcast/plan creation need these playbooks; standalone
`update_artifact` edits existing assigned, editable artifacts using the common validated patch contract; it does not grant plan creation.
The 14 goal tools retain goal-scoped guidance rather than granting it to ordinary runs. Authoring
skills are role-specific guidance, not prerequisites of generic workspace or review tools. Export,
web/research, memory/wiki, conversation/attachment/KB retrieval, MCP discovery, delegation, models,
settings, YouTube, and other utilities are self-contained tools; they must not pull in
report preparation, brand, authoring, or unrelated specialist skills. Their resource/tool dependencies
remain as listed below. Revisit this explicit contract when introducing a tool that needs a playbook.

## Adding a tool

Decorate a function under `tools/<domain>/`:

```python
from agentflow_core.extensions.api.tools import tool


@tool(auth="service", supports_async=True)
async def enrich_account(account_id: str) -> dict: ...
```

`auth` is the developer-facing execution contract: `user` requires the active request bearer token, `service` uses service/client/provider credentials, and `internal` uses tenant/user context plus the installation’s internal proxy authentication. One extension can declare `AgentFlowExtension.internal_proxy_available`, a synchronous check returning a boolean. The extension owns its transport credentials and supplies the authenticated client. The dispatcher and worker each check availability, including for jobs queued before credential rotation. Omit `auth` when a tool has no declared auth policy. Set `supports_async=True` only for tools that can safely run through the background worker; only those tools expose the framework-owned `blocking` control to the LLM.

### Tool source and assignment requirements

Clients label code-supplied tools **Standard**. The persisted source contract remains
`system`, `custom`, `mcp_server`, or `toolkit`; source describes who provides a tool,
not whether an agent needs it. New-agent recommendations are optional selections.
`save_as_file` is recommended for user-created agents and included in the shared
bundled-agent defaults; restricted authoring agents retain their explicit manifests.

`agentflow_core/agent_tool_requirements.py` reconciles required assignments:
the conversation tools (`get_cached_result`, `search_current_conversation`,
`search_past_conversations`, `read_conversation`), attachment tools (`search_attachments`,
`search_attachment_text`, `read_attachment`), mention refresh (`get_mention_context`), resource loaders and skill dependencies,
parent controls for active children, `message_agent` for active parent/child relationships, MCP resource
listing/reading when MCP tools are assigned, and `update_artifact` when optional `planning` is assigned. Parent
messaging is offered only during noninteractive delegated runs. Catalog responses expose
possible requirement labels through `required_for`; assignment responses expose actual
reasons through `required_by` and distinguish managed grants with `automatically_attached`.
Skill uploads preserve portable frontmatter such as `license`, `compatibility`, and `metadata`.
The import preview identifies additional keys that AgentFlow preserves without applying. This includes
`allowed-tools`. Declare exact AgentFlow tool names under `required_tools` when the skill depends on them.
Support files, including scripts, are available as text through `load_skill`. Loading a skill never executes a file.

Tool companions use `required_tools`; conditional run additions use `available_during`.
The memory switch controls automatic recall and saved memory. Explicit conversation
search/read remains available with user, conversation, agent, and signed runtime access checks.

Resource and relationship writers reconcile within their transaction and agent locks.
Companion requirements expand transitively from current resource and explicit tool roots;
managed grants never become independent roots that keep a removed dependency alive.
Removing the last requirement deletes only managed grants, retains independently selected
tools, and restores a legacy opt-out that was overridden while a capability required it.
An individual or tenant-wide disable returns HTTP 409 while a requirement remains;
missing or disabled prerequisites reject new configuration atomically. Existing KB management
markers are adopted during reconciliation without a schema migration.

Run-only requirements are resolved before chat prompt construction. `Agent.with_runtime_tool_catalog()`
clones the registry/policy maps without mutating the source agent or writing assignments. Active goals
receive lifecycle tools; run-scoped KBs, skills, and artifacts receive their readers/loaders. Candidates
are active Standard definitions only, with tenant approval/timeout policy and execution fingerprints.
The executor revalidates the agent and catalog policy under the normal execution-start locks, including
after approval waits. A disabled or changed tool fails closed. Explicit `selected_tools` and signed
resource restrictions remain enforced; a run requiring an excluded automatic tool is rejected clearly.
An explicit selection also bounds a worker's inherited callable names. Coordination retains the executing worker's
own assignments, policies and child relationships; its background-only grants keep their existing runtime visibility.
Independently configured specialists retain their own catalogs.
MCP resource readers also recheck the live source tool assignment immediately before the protocol request,
so retaining a reader or a stale resolved tool set cannot retain access to an unassigned server.

Run preparation adds one bounded catalog read (up to the run-requirement tool set), with no external
I/O or database writes. Run-grant revalidation adds two set-based reads for any batch size. Persistent
convergence retains constant query count across agent/tool counts. Single-tool assignment only invokes
companion convergence for MCP source tools or declared companion owners, avoiding extra reconciliation
for every tool in a toolkit import. Catalog GET/count surfaces continue reporting persisted assignments.

### Complete bundled-tool disposition

Every bundled `@tool` under `tools/` has one of these attachment policies. Standard is origin; these are
independent attachment policies. New source tools need an explicit disposition before adding a requirement.

| Family | Tools | Attachment policy |
| --- | --- | --- |
| Conversation recovery | `get_cached_result`, `search_current_conversation`, `search_past_conversations`, `read_conversation` | Required baseline; explicit history search/read works with automatic memory off. |
| Attachments | `search_attachments`, `search_attachment_text`, `read_attachment` | Required baseline; authorization remains per file/user/conversation. |
| Mentions | `get_mention_context` | Required baseline; available mention types and resolver access remain enforced. |
| KBs | `retrieval`, `read_kb_document`, `view_file` | Assigned KB or authorized run KB scope adds these tools; neither is preselected on new agents. Independent retrieval also requires the source reader. An empty run KB scope hides `retrieval` and `read_kb_document`. See the [KB audit](agent-resource-dependencies.md#knowledge-base-audit). |
| Skills/artifacts | `load_skill`, `load_artifact_spec` | Assigned resource or authorized run resource scope; skills also declare their tool requirements. |
| Authored artifacts | `read_artifact`, `update_artifact`, `interact_artifact` | Optional; `read_artifact` and `update_artifact` are preselected for new agents. Artifacts are authored with their inline content tag. |
| Artifact creation | Assigned XML tag | Saved automatically. Pass XML directly to save_as_file or wait_for_artifact_response for new files or reviews. |
| Delegation | `message_agent`, `get_agent_progress`, `stop_agent`, `wait_for_event` | Active relationship requirements, with existing invocation visibility. |
| MCP resources | `list_mcp_resources`, `read_mcp_resource` | Assigned MCP source; run-visible MCP tools and current source authority gate actual access. |
| Planning | `planning`, `update_artifact` | Planning is optional and not preselected for new agents. Selecting it includes its Plan output, playbook, and managed updater. |
| Goal entry/reopen | `start_goal`, `reopen_goal` | Optional explicit assignments; excluded from new-agent and bundled defaults. The app starts/reopens goals through the conversation API. |
| Active goal lifecycle | `update_goal`, `update_goal_criteria`, `update_goal_journal`, `checkpoint_goal`, `complete_goal`, `cancel_wait`, `search_workflow_events`, `delay`, `wait_until`, `wait_for_any`, `wait_for_artifact_response` | Run additions only while goal mode is active, preserving goal feature/actor/action checks. |
| Export/workspace | `save_as_file`, `write_file`, `edit_file` | Optional; export recommended for general agents. Uploads do not grant writers; restricted authoring manifests stay restricted. |
| Saved memory | `save_memory`, `forget_memory`, `recall_memory` | Optional, respecting saved-memory settings and ownership. |
| Wiki | `load_wiki`, `write_wiki`, `edit_wiki`, `move_wiki`, `delete_wiki` | Optional; existence of wiki content does not grant write operations. |
| Research/web | `search_web`, `get_url_context` | Optional; no automatic network capability from an input URL. |
| Creation/models | `generate_image`, `model_council` | Optional, retaining artifact and delegation contracts. |
| Data analysis | `python_analysis`, `python_stats`, `forecast_timeseries` | Optional; `python_analysis` and `python_stats` code runs on Pyodide in the SugarBun sandbox with no host file, network, environment or subprocess access. `forecast_timeseries` runs fixed in-process exponential smoothing over a cached dataset. |
| General utilities | `calculator`, `search_youtube_videos`, `list_youtube_videos`, `get_youtube_transcript`, `ask_question`, `read_settings`, `edit_settings`, `read_budget_status` | Optional; interactive/client/auth rules remain enforced. |

`load_data` and `list_tables` are
unregistered helpers in this checkout, so they are not attachable.
Tenant-created tools, imported MCP tools, toolkits, and extension tools keep their own catalogs and are never
labelled Standard. Run one version of the catalog writers across API and worker instances.

## Adding a mention type

A mention type pairs a definition (under `mentions/`) with a provider that knows
how to search and resolve its entities:

```python
class SupportTicketMentionProvider(MentionSearchProvider):
    key = "support_ticket"

    async def search(self, definition, *, query, limit=10, context=None): ...  # options for the picker

    async def hydrate(
        self, definition, *, ref_id, ref=None
    ): ...  # MentionHydrationResult(id=..., name=...) or None if it is gone

    async def hover(self, definition, *, ref_id): ...  # optional MentionOptionHover, fetched only when someone hovers
```

`search` alone is not enough. Badges render from `POST /mentions/resolve`, which
calls `hydrate` — a provider without one resolves to `unavailable`, so every
badge of that type renders greyed and unclickable no matter how well search
works. The base implementation raises rather than echoing the caller's label,
because a provider that silently returned the id would reintroduce exactly the
stale-name bug this contract exists to prevent.

Three rules the contract enforces:

- **`name` is an output.** `hydrate` resolves it from the source; it never
  returns a name it was handed. An entity that no longer exists returns `None`,
  not a stub carrying the ref's label.
- **Identity and content are separate tiers.** `hydrate` is called for every
  badge in a transcript, so keep it to identity. `hover` is called for one badge
  when someone points at it, and is where record content belongs. Folding hover
  data into `hydrate` makes rendering a transcript fetch content nobody asked
  for.
- **Appearance and click behaviour belong to the definition**, not the persisted
  tag, so a tenant recolouring a badge or retargeting its drawer applies to
  transcripts already written.

`tests/unit/framework/test_mentions.py` asserts every bundled definition has a
provider that can hydrate. External providers are not covered by that test —
the same rule applies to them.

Provider keys have one concrete adapter. Re-registering that same instance is
idempotent; a different concrete adapter or a placeholder cannot overwrite it.
A concrete adapter may complete an existing placeholder. Repeating an identical
placeholder declaration is safe, but conflicting placeholder metadata is an error.
Placeholders explicitly report generic search/hydration/configuration unavailable;
they do not provide a working implementation merely by satisfying registration.

Definitions, picker/hydration providers and runtime entity resolvers serve distinct
phases. Presentation uses the validated `MentionDisplayConfig` wire, including
optional single-token CSS classes. Those fields are consumed by existing clients
and extension content; changing their ownership requires a coordinated client and
persisted-definition migration, not dropping them from Core responses.

## Customer-owned toolkits

Customers do not write into this repo. A tenant admin imports a JavaScript
toolkit module through the API; AgentFlow parses JSDoc `@tool` metadata from the
source, archives the module to that tenant's S3 bucket under `toolkits/`, and
creates tenant-local DB-backed tools with `source="toolkit"`.

The validate/import request body is `source`, `module_name`, and optional
`filename` (default `module.ts`). The legacy `manifest` JSON shape is rejected
with HTTP `422` and an explicit migration error.

```typescript
/**
 * @tool
 * @name customer_echo
 * @description Echo a value.
 * @param value - Input value
 */
export async function customer_echo(value) {
  return { value };
}
```

```json
{
  "source": "/** @tool ... */ export async function customer_echo(value) { return { value }; }",
  "module_name": "acme-tools",
  "filename": "module.ts"
}
```

Flow:

1. `POST /api/v1/toolkits/validate` with `{ "source": "...", "module_name": "acme-tools" }` to preview discovered tools.
2. `POST /api/v1/toolkits/import` with the same body. Import adds tools to the tenant catalog; agents choose them separately.
3. `GET /api/v1/toolkits` to list imported customer toolkit modules.
4. `GET /api/v1/toolkits/{module_name}/export` to round-trip the archived source.
5. `DELETE /api/v1/toolkits/{module_name}` to uninstall every tool in the module.

If a tool needs platform integration credentials, declare
`@integrationDependencies.<integration_id> required` in JSDoc. Those dependencies
are persisted on the tool configuration and resolved at execution time through
the tenant external API key service. Customer toolkit tools always run through
secure execution in the JavaScript sandbox; imports fail closed if the runtime
contract cannot be prepared.

The module contract is intentionally narrow: each exported function (or exported
`const` function) becomes one tool, tool names must satisfy the sandbox naming
rules, and args schemas are derived from the TypeScript signature plus `@param`
descriptions. `export default`, overloaded exports, `export declare function`,
and destructured or rest parameters are rejected, because calls map named
arguments onto plain parameter names.

AgentFlow interprets the JSDoc tags itself, whichever engine discovered them:

- `@allowNet ["api.example.com", "files.example.com"]` is the only network
  allowlist form: one tag per tool, a JSON array (it may span lines) of bare
  hostnames. Spaces around a hostname are trimmed; schemes, ports, paths,
  trailing dots, IP literals, and an empty list are errors. At most 10 distinct
  hosts. Every allowlisted host must resolve to a public address: a name that
  resolves to a private, loopback, link-local, or metadata address (including
  `.internal` and `.local` names) is refused, because tool source is
  tenant-authored. Without `@allowNet` a tool has no network.
- `@requireApproval` alone (or exactly `true`) requires approval; exactly
  `false` does not; any other value (`yes`, `TRUE`, ...) is an error.
- `@tags read only, crm` splits on commas only, so a tag may contain spaces.
- `@group` (or `@category`), `@icon`, `@timelineSource`, `@name`, `@description`,
  and `@integrationDependencies.<integration_id> required|optional|runtime_only`.

Operational checks:

- Production should leave `CUSTOMER_TOOLKITS_ENABLED` enabled and set
  `CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER=true` or `ENVIRONMENT=production`;
  either makes startup/readiness fail closed when the SugarBun sandbox is
  unavailable.
- Toolkit policy flags are validated installation settings; malformed boolean values fail process startup. Unset sandbox requirements inherit the environment policy. Explicit false disables the readiness requirement, and configuration changes require a restart.
- Customer JavaScript/TypeScript is discovered and run only by SugarBun. The
  image installs the `sugarbun` Python package (which carries its CLI) and the
  distro `libjavascriptcoregtk-6.0-1`; `SUGARBUN_CLI` overrides the CLI path.
- Tenant-created tools with `function_code` are JavaScript modules with
  `sandbox_mode="sugarbun"`; migration `0501_sandbox_mode_sugarbun` renamed the
  former `deno` value in tool configurations and draft-tool artifacts. No
  runtime executes Python `function_code`. Migration
  `0337_archive_python_function_code_tools` archived every saved Python
  function-code tool (`available = false`, `archived_at` set,
  `configuration.disabled_reason = "python_function_code_retired"`) and deleted
  its agent assignments. Recreate such a tool as a JavaScript tool, or use
  `python_analysis` for Python analysis.
- Inline Path A tools do not require S3. Imported Path B modules do: configure
  `S3_ENDPOINT_URL` (or `AWS_ENDPOINT_URL_S3`) for S3rver, LocalStack, or MinIO
  during local development, then provision the tenant bucket with
  `make s3-create-bucket TENANT=<tenant> S3_ENDPOINT_URL=<endpoint>`.
- `python_analysis` and `python_stats` run on Pyodide inside a stateful SugarBun
  worker (`agentflow_core/sandbox/pyodide/runner.ts`); no other runtime is involved. Each
  run uses a single-use Python worker that has no network grant and may read only the vendored assets in
  `AGENTFLOW_PYODIDE_DIR` (default `/opt/agentflow/pyodide`, pinned with sha256 in
  `agentflow_core/sandbox/pyodide/assets.json` and provisioned by `agentflow_core/scripts/fetch_pyodide_assets.py`). The standard library and the
  packages ship with their compiled bytecode (`scripts/build_pyodide_bytecode.py`; the upgrade steps are in
  `agentflow_core/sandbox/pyodide/packages/NOTICE.md`);
  the worker is discarded afterwards and one pre-warmed spare per tenant serves the
  next run. `SANDBOX_MAX_PYTHON_WORKERS` (default `2`) caps running workers plus spares
  per API replica, and `SANDBOX_PYTHON_MEMORY_LIMIT_MB` (default `1024`) caps each
  worker's WebAssembly memory; SugarBun kills a worker whose process passes that cap plus
  608 MB (1,632 MB by default). A worker gets `SANDBOX_PYTHON_STARTUP_TIMEOUT_SECONDS` (default `60`) to load
  Pyodide: about 1.5 seconds on Linux, and over a minute on macOS, where JavaScriptCore
  interprets WebAssembly, so raise it for local macOS runs.
- Validate the release image, not only a developer shell:

```bash
uv run python agentflow_core/scripts/check_sandbox.py
```

### SugarBun sandbox

- Validation and import run `sugarbun inspect` for code facts (names,
  descriptions, `param_names`, the input schema, and raw JSDoc tags) and then
  `sugarbun bundle --toolkit` to prove the module bundles. Imports are checked on
  the syntax tree: only `@agentflow/sandbox` is a bare import, and `require()`
  is refused. `.tsx` modules are not supported.
- `@agentflow/sandbox` is bundled into every module as a SugarBun virtual
  module: `agentflow_core/sandbox/agentflow-sandbox/sdk/integration.ts`, a single
  self-contained file whose host transport is `sugarbun.hostCall`.
  `SandboxHostBridge` answers `integration.credential` with the tenant,
  declared-dependency, availability, and scope checks.
- Execution bundles each distinct module once per replica and calls it on a warm
  worker. Workers are keyed by tenant and bundle hash. `SANDBOX_MAX_WORKERS`
  (20) caps the replica, `SANDBOX_MAX_WORKERS_PER_TOOLKIT` (4) caps one
  tenant's toolkit, `SANDBOX_WORKER_IDLE_TTL_SECONDS` (300) reaps idle workers,
  and a call waits for a free worker until its own execution timeout. Each call
  runs in a fresh JavaScript context with no network, environment, file or
  certificate grants. `fetch` is AgentFlow's: every request goes to the host as
  `http.request`, which allows only the tool's `@allowNet` hosts, resolves them
  to public addresses itself, refuses redirects, caps each request and response
  body at 1 MiB, and applies the eval egress guard. `SANDBOX_WORKER_MEMORY_MB`
  (128), `SANDBOX_MAX_BODY_MB` (1) and `SANDBOX_MAX_RESULT_BYTES` (1 MiB) set
  the worker caps.
- A timeout kills the worker and is reported as `TIMEOUT`; guest errors are
  reported as `SECURE_EXECUTION_ERROR` with the error's first line and no stack.
- Without a delegated cgroup (`SUGARBUN_CGROUP`), as on ECS Fargate, SugarBun
  caps memory with a supervisor watchdog and applies no CPU share limit. The
  readiness probe reports `memory_limit` as `cgroup` or `watchdog`.

Every tenant-owned sandboxed tool execution emits redacted telemetry with the
tenant, tool name, toolkit id/version, sandbox mode, success/failure, duration,
timeout, and failure class. Inputs, results, and credential values are not
logged.

## Adding a code-managed KB template

Tenant-created KBs are DB/API owned. Use a KB template when you want a repeatable product seed or onboarding recipe:

```yaml
schema_version: 1
kind: knowledge_base_template
template_only: true
name: Public Documentation
description: Public documentation content for a tenant.
agents: [MainAgent]
source:
  type: website
  url_from: tenant.website_url
  crawl:
    max_depth: 3
    max_pages: 20
    delay_seconds: 1.0
defaults:
  group: Knowledge Bases
  icon: web-crawl
  chunking:
    strategy: html
    chunk_size: 1200
    overlap_percentage: 0.125
```

`template_only: true` exposes the recipe to tooling/UI without auto-creating a KB. Concrete system seeds add a stable `id`, optional `tenants: [...]`, and a concrete `source.path` or `source.url`; bootstrap syncs those into the tenant DB and assigns them to the listed agents. Dynamic bindings such as `tenant.website_url` are resolved by onboarding/UI flows, not by developers editing YAML per tenant.

---

## Customer / external extension

A customer application composes AgentFlow from explicitly configured
`AgentFlowExtension` descriptors. One descriptor owns both the code registration
callback and the additive content root, so a deployment cannot accidentally load
only half of an extension.

There is no package scanning or entry-point discovery. An installed package does
nothing unless its module is named in `AGENTFLOW_EXTENSION_MODULES`. Each module
must export exactly one `extension` descriptor with a stable lowercase kebab-case
id, semantic version, and supported extension API version. Duplicate ids fail
startup. If a registration callback fails, fix its cause and restart the process.
The loader preserves the failure because callbacks can leave partially registered
providers, tools and jobs.

### Scope access policy

A registered scope resolver opts in by **inheriting** either or both abstract classes from
`agentflow_core.extensions`. Matching method names alone have no effect. Registration stays the same.

- `ConversationScopePolicy.conversation_read_scope(*, path)` returns `"tenant"` for a root only,
  `"exact"` for one partition, or a nonempty `frozenset[str]` of immediate child types to include
  alongside the selection. Core lists children once for the authenticated principal. Each must be
  enabled, match the selected parent and provider, and have an allowed type. Scope identity includes
  the authenticated tenant and the entire path from its mapped root.
- `PersonalScopePolicy.authorize_personal_scope(*, principal, scope, is_tenant_admin)` checks the
  caller's selection. `require_personal_scope_partition(*, scope)` checks eligibility for personal
  Wiki and Memory when partitioning is active. Both return only `None` on success.

These methods are synchronous local checks. Raise `PermissionError` to deny. Errors and unexpected
answers deny access. Without the corresponding base class, account reads stay exact, HQ includes
accounts, and product and tenant roots retain tenant-wide reads. Personal selection retains account
and HQ for admins and only the signed account for other callers. Partitioning remains off by default.

### Code module

Use one small composition module in the customer-owned package. This illustrative fragment combines several registration paths. The
functions it calls but does not define (`customer_current_user`, `customer_configuration_is_available`) and the
`customer_agentflow.*` modules stand for your own code. [The hello extension](#walkthrough-the-hello-extension)
is the runnable minimum.

```python
from pathlib import Path

from fastapi import APIRouter, Depends

from agentflow_core.app.extension_api import AuthenticatedPrincipal, get_current_principal
from agentflow_core.extensions import (
    AgentFlowAPI,
    AgentFlowExtension,
    ExtensionApiRouterMount,
    ExtensionMigrationSet,
    IntegrationField,
    IntegrationManifest,
    IntegrationProbeBinding,
    ProbeResult,
    RequestUserProfile,
)

# Every extension route depends on the host's principal check. Routers missing it are rejected at startup.
api_router = APIRouter(prefix="/customer", tags=["customer"], dependencies=[Depends(get_current_principal)])


@api_router.get("/accounts/{account_id}")
async def get_customer_account(
    account_id: str, principal: AuthenticatedPrincipal = Depends(get_current_principal)
) -> dict[str, str]: ...


async def probe_customer_system(credentials: dict[str, str]) -> ProbeResult: ...


async def refresh_customer_accounts(tenant_id: str, config: dict[str, object]) -> dict[str, object]: ...


async def close_customer_connections() -> None: ...


async def load_request_user_profile() -> RequestUserProfile | None:
    profile = await customer_current_user()
    if profile is None:
        return None
    return RequestUserProfile(
        title=profile.title,
        department=profile.department,
        is_manager=profile.is_manager,
    )


def require_configuration() -> None:
    if not customer_configuration_is_available():
        raise RuntimeError("Customer system configuration is unavailable")


def setup(af: AgentFlowAPI) -> None:
    from customer_agentflow.agents import CustomerAgent
    from customer_agentflow.auth import CustomerRuntimeAuthProvider
    from customer_agentflow.workflow_events import CustomerWorkflowEventProvider
    from customer_agentflow import tools as _tools  # imports @tool definitions

    af.agents.add("CustomerAgent", CustomerAgent)
    af.auth.runtime_provider("customer", CustomerRuntimeAuthProvider())
    af.events.workflow_provider(CustomerWorkflowEventProvider())
    af.agents.tool_defaults("CustomerAgent", {"customer_lookup"})
    af.agents.relationship_defaults("CustomerAgent", {"DefaultSubAgent"})
    af.agents.artifact_defaults("CustomerAgent", {"warehouse_query_result"})
    af.policies.catalog_exposure(
        policy_id="customer.catalog",
        hidden_tools={"internal_admin_probe"},
        hidden_artifacts={"internal_audit_record"},
    )
    af.routes.add(
        "customer.api",
        api_router,
        mount=ExtensionApiRouterMount.API_V1,
    )
    af.auth.request_user_profile(load_request_user_profile)
    af.integrations.probe("customer_system", probe_customer_system)
    af.integrations.manifest(
        IntegrationManifest(
            provider_id="customer_system",
            display_name="Customer system",
            category="records",
            description="Customer-owned record system.",
            auth_scheme="api_key",
            fields=(
                IntegrationField(
                    field_id="api_key",
                    key_id="customer_system_api_key",
                    display_name="API key",
                    env_vars=("CUSTOMER_SYSTEM_API_KEY",),
                    description="API key for the customer system.",
                ),
            ),
            docs_url="https://customer.example/docs",
            probe=IntegrationProbeBinding(probe_id="customer_system"),
            capabilities=("records",),
        )
    )
    af.lifecycle.readiness_check("customer_system.configuration", require_configuration)
    af.lifecycle.scheduled_job(
        "customer_account_refresh",
        schedule="0 6 * * *",
        timezone="UTC",
        handler=refresh_customer_accounts,
    )
    af.lifecycle.shutdown_hook("customer_system.connections", close_customer_connections)


extension = AgentFlowExtension(
    id="customer-agentflow",
    version="1.0.0",
    setup=setup,
    content_root=Path(__file__).resolve().parent / "content",
    migrations=ExtensionMigrationSet(
        versions_root=Path(__file__).resolve().parent / "migrations" / "versions",
    ),
)
```

Configure the exact module path:

```bash
export AGENTFLOW_EXTENSION_MODULES=customer_agentflow.extension
```

The descriptor is a composition boundary, not a second framework. Tools still
use `@tool`; agents use `af.agents.add`; auth, scope, and
tenant providers use the provider helpers in `agentflow_core.extensions`; integration manifests and probes use
their existing registries. The callback imports/registers those code capabilities
explicitly. The content root supplies prompts, artifacts, skills, knowledge
bases, mentions, and entity resolvers through the same discovery code as core.

Registration callbacks are a fail-stop startup boundary. Perform fallible
configuration validation before importing modules or mutating registries. If a
callback raises, AgentFlow rejects startup even when loose content discovery is
enabled; arbitrary decorator/import side effects are not transactionally rolled
back, so the failed process must terminate and restart after the problem is fixed.

Supported extension capabilities are:

| Capability | Registration path |
|---|---|
| Agents and sub-agents | decorators plus `af.agents.add` in `setup(af)` |
| Resource assignment and access policy | `af.policies.resource` in `setup(af)` |
| Tools | `@tool` modules imported by `setup(af)` |
| Admin/machine/runtime auth, scope directory/resolution, tenant mapping | `af.auth.admin_provider`, `af.auth.machine_provider` (optionally with `MachineTokenMatcher`), `af.auth.runtime_provider`, `af.scopes.directory`, `af.scopes.resolver` and `af.scopes.tenant_mapping` with the `AuthProvider`, `AuthPrincipal`, `ScopeRef`, `ScopePath`, `ScopeLevel`, `ScopeOption` and `TenantMapping` contracts |
| Integration catalog and health probes | `af.integrations.manifest` and `af.integrations.probe` |
| Bindings for an existing core integration | `af.integrations.manifest_bindings(...)` |
| Workflow event catalog and external goal waits | `af.events.workflow_provider(...)` in `setup(af)` |
| Shared integration actions and grants | `af.integrations.shared_provider(...)` in `setup(af)` |
| Native integration provisioning | `af.integrations.native_provisioner(...)` |
| Shared client singleton ownership | `af.tools.client(...)` |
| Default agent-tool and agent-relationship assignments and readiness | `af.agents.tool_defaults`, `af.agents.relationship_defaults` and `af.lifecycle.readiness_check` |
| Client catalog exposure | `af.policies.catalog_exposure(...)` with exact tool and artifact names |
| Trusted HTTP endpoints | `af.routes.add(...)` with an explicit `API_V1` or `FIXED_PATH` mount; every route depends on `get_current_principal`/`get_current_user` or is listed in `public_routes` with a reason |
| Scheduled jobs | `af.lifecycle.scheduled_job(...)` with an exact cron, timezone, and async handler |
| Bounded process cleanup | `af.lifecycle.shutdown_hook(...)` with a stable id and async callback |
| Installation platform-model policy | `af.policies.platform_model(...)` with code-owned specs and exact platform replacements |
| UI streaming tags | `af.events.streaming_tags(...)` with each extension-owned tag declared as buffered or unbuffered |
| Request user-profile enrichment | `af.auth.request_user_profile` |
| Deterministic eval environments | `af.evals.environment(EvalEnvironmentContribution(...))` in `setup(af)` |
| Prompt blocks, artifacts, skills, KBs, mentions, entity resolvers | descriptor `content_root` |
| Extension-owned tenant schema | descriptor `migrations=ExtensionMigrationSet(versions_root=...)` |

Installations that placed Python modules in the former top-level `toolkits/` prototype must
import those modules in their extension's `setup(af)` before updating Core. Their existing
`@tool` definitions register through the same tool registry. Tenant JavaScript toolkit imports
continue to use the catalog API.

### HTTP routes and authentication

Core has no app-wide auth middleware; each route declares its own. When extension routers mount, Core rejects
any route that does not depend on `get_current_principal` or `get_current_user` from `agentflow_core.app.extension_api`, directly or
through another dependency. A route that is deliberately public, or verifies its own credential (a JWKS document, a
token exchange that checks a partner's bearer, a healthcheck), is listed with the reason it needs no AgentFlow
principal. Paths are the router's own paths, before the `/api/v1` mount prefix:

```python
from agentflow_core.extensions import AgentFlowAPI, ExtensionApiRouterMount


def setup(af: AgentFlowAPI) -> None:
    af.routes.add(
        "customer.keys",
        keys_router,
        mount=ExtensionApiRouterMount.FIXED_PATH,
        public_routes={("GET", "/.well-known/jwks.json"): "Public signing keys for delegated tokens."},
    )
```

Startup also fails on a listed route the router no longer serves, or one that already verifies a principal. Each
public route is logged at startup (`extension_api_router.public_route`). `/internal/*` is reserved for Core.
Extension routers carry FastAPI HTTP routes only: a WebSocket route, a mounted sub-application or a raw Starlette
route fails at startup, because Core cannot check its authentication.

### Shared chat preferences

An extension can opt its installation into shared chat preferences with
`AgentFlowExtension(..., tenant_chat_settings=True)`. Without it, each user owns their chat preferences. If any loaded
extension opts in, `/api/v1/settings` reads and chat execution use `tenant_config.chat_settings`; PATCH and reset
require tenant-admin authority, and responses have `user_id: null`. HQ/account overrides overlay this baseline.
Shared preferences start from application defaults; existing personal settings are neither copied nor deleted, and
turning the flag off restores them. The `edit_settings` tool's user scope rejects writes in shared mode; tenant admins
use the settings API. The flag covers the complete chat-preferences document, including personalization, appearance,
memory, and default chat agent. Agent display names remain independently tenant-owned.

### Installation-owned system-agent relationships

`register_agent_relationship_defaults(parent_name, child_names, *, excluded_child_agent_names=())`
adds default child relationships and can exclude exact declared children for one installation.
For example, `register_agent_relationship_defaults("MainAgent", (), excluded_child_agent_names=("ResearchAgent",))`
removes only that direct edge; it does not delete ResearchAgent or other parents' relationships.
Names are validated against the completed implementation registry at startup, including known tenant-disabled agents.
Explicit extension additions and exclusions for the same edge are contradictory and fail startup.
Without exclusions, decorator and additive defaults retain their existing behavior.

Tenant bootstrap applies exclusions after the declared/additive union, then reconciles the existing
active code-managed graph under its normal agent locks and transaction. This removes existing active or disabled
edges between active system agents, preserves user-created agents and their relationships, and refreshes sub-agent counts.
Known implementations remain valid exclusion targets when their tenant agent row is disabled; the existing
bootstrap ignores edges involving those inactive agents until the agents become active again.
Relationship rows have no assignment provenance: a manual re-add of an excluded system edge is also removed
on later bootstrap. This is an installation graph policy, not a runtime ban or a user-choice-aware initial selection.
Removing the exclusion permits the ordinary declared default to be inserted active on the next bootstrap.
No relationship IDs, agent definitions, conversation history or migration lineage change.

### Resource assignment and access policy

Targeting and default assignment are different contracts. Static prompt `agents`
and `roles` choose eligible render targets. On configurable dynamic blocks,
`agents` also names code-agent defaults; user-created agents may choose the block,
and the persisted ordered prompt composition owns the actual selection. Skill
frontmatter `agents` and artifact decorator `agent` contribute default resource
grants; `register_resource_policy` replaces their declared default targets, while
`register_agent_artifact_defaults` adds grants. Tenant convergence grants accepted
resources only where the assignment is absent and applies explicit exclusions.
Tool declarations do not name consuming agents: agent manifests/contributions own
those defaults, while active persisted assignments own runtime availability.

Core's MainAgent can author skills, tools, and custom artifact definitions directly.
An installation can choose a dedicated agent through `register_resource_policy`:

```python
from agentflow_core.extensions import AgentFlowAPI


def setup(af: AgentFlowAPI) -> None:
    af.policies.resource(
        "skill",
        "skill-authoring",
        default_agents=("CustomerAuthorAgent",),
        excluded_agents=("MainAgent",),
        admin_only=True,
    )
```

The resource type is exactly `skill` or `artifact_type`. Defaults replace the bundled
agent targets for that resource; exclusions deactivate existing assignments only on
system agents during tenant convergence. Resource definitions and user-created agents
remain intact. `admin_only` also filters runtime catalogs and direct skill/spec loads,
including customer runtime sessions carrying administrative scope strings. Registration
is idempotent for identical policy; conflicting ownership and unknown targets fail startup.
Without a registered policy, ordinary assignment and runtime-scope rules apply.

Migration `0268_restore_main_authoring` restores the six MainAgent authoring assignments
disabled by the former bundled policy once. That policy did not record why an assignment
was disabled, so the migration cannot distinguish a previous user choice from a forced
disablement. Later user changes remain authoritative. Configured installation exclusions
are applied during tenant bootstrap. Removing an extension policy
does not reactivate its previously excluded assignments; they can be reassigned normally.

### Scope directory levels

Declare a list or tuple on your existing directory provider. Register the provider as usual in the extension's
`setup(af)` callback. The example returns no options until you supply the lookup for the requesting principal.

```python
from agentflow_core.extensions import (
    AgentFlowAPI,
    AuthPrincipal,
    ScopeLevel,
    ScopeOption,
    ScopeRef,
)


class Places:
    scope_levels = (
        ScopeLevel("region", label="Region", can_enter=False, can_create=True),
        ScopeLevel("plant", label="Plant", parent="region", can_enter=True, can_grant=True, can_create=True),
    )

    async def list_scope_options(
        self, *, principal: AuthPrincipal, parent: ScopeRef | None = None
    ) -> list[ScopeOption]:
        return []


def setup(af: AgentFlowAPI) -> None:
    af.scopes.directory("places", Places())
```

Each level has at most one parent. Several levels can share a parent. Use its ID in `parent`, which appears as
`parent_level_id` in `GET /api/v1/admin/scopes/providers`. Declaration order controls display order.
Registration rejects blank or whitespace-padded IDs and labels, duplicate IDs, missing parents, cycles and
non-boolean rule values other than `None` for typed levels.

| Rule | What the level supports |
| --- | --- |
| `can_enter` | Choosing a scope as the current place of work |
| `can_grant` | Granting access at this level |
| `can_create` | Adding a scope from the web app |

Each rule describes the level and **never grants permission to a person**. The server must authorize each request
for the specific person and scope. If access is unclear, deny it. Omitted rules mean unstated (`None` in Python,
`null` in JSON). Explicit `False` means the level does not support the action. In the example, regions cannot
be entered and the provider says nothing about granting access to a region.

### Recording usage by scope

Registering a directory and resolver alone leaves the default tenant budget context's
`reporting_lineage` empty. A per-scope caching report selects tenant-attributed usage
whose recorded lineage contains the requested scope. Include every segment of the
verified path so a request at a site also counts toward its parent area.

Use the existing primary budget context provider. Build its `reporting_lineage` from the
`scope_path` Core passes to the provider. For each segment, use its `ref.provider`,
`ref.scope_type` and `ref.scope_id` as the lineage entry's `provider`, `subjectType` and
`subjectId`. Keep the default tenant attribution subject. Leave unscoped calls unchanged.
The provider must support read-only calls without a run and produce the same reporting
ancestry and attribution for an administrator as for a member using that path.

After verifying the recorded rows, **set the date to the first full UTC day after recording
was switched on**. Choose a day covered for every tenant and level served by the provider.
The declaration makes a statement about the past. It never enables recording or fills in old rows.

Pass your existing `scoped_context` callback to the budget provider in `setup(af)`.

```python
from datetime import date

from agentflow_core.extensions import AgentFlowAPI


def setup(af: AgentFlowAPI) -> None:
    af.budgets.primary_context_provider(scoped_context)
    af.budgets.scoped_cache_coverage("places", recorded_since=date(2026, 4, 12))
```

Declare each provider once, using its exact ID and a Python `date`. Strings and datetimes
are rejected. Both the offline extension check and the test kit warn if the primary provider
is missing.

`GET /api/v1/admin/usage/cache-reports?range=30d` requires tenant admin permission and
a verified selection using the usual scope headers. Directory capabilities for entering,
creating or granting scopes do not grant report access. Core checks the **current** context
for a matching lineage entry and tenant attribution. It cannot verify historical completeness.

- A response with `status="not_recorded"` has no totals. Its reason is `undeclared`,
  `future` or `incompatible` (missing ancestry or different attribution). Only an absent
  route or undeclared coverage permits a legacy lookup.
- When recording began within the range, `coverage_limited` is true and `since` gives
  the first included UTC date. A covered period with no requests has zero totals.
- Refreshing summaries return HTTP 503 with `usage_summary_refreshing`. Provider failures
  and timeouts are errors. Retry the request without switching scopes or using tenant totals.

Declaring coverage lets the web app show a per-scope caching report. If the Core route is
absent or coverage is undeclared, the Caching tab keeps its previous data source. Standalone
uses its legacy report where supported. Other providers use the Cost summary, including
the **This month** range. The summary follows the extension's attribution and reporting
entitlements. Without scope-specific attribution or restrictions, it can include the whole
tenant, just as it does elsewhere on the Cost page.

### Optional scope management

Use the existing directory registration. On the directory instance set a plain attribute, for example
`self.scope_management = ScopeManagement(grant=self.grant, revoke=self.revoke, list_grants=self.lookup)`.
Import the types below from `agentflow_core.extensions`. Only callbacks in this declaration enable operations.
Use a fully typed `scope_levels` hierarchy. For a configured directory, call
`GET /api/v1/admin/scopes/management?provider_id=...`. The response lists declared `operations` and effective
operations `by_level`. Combine this with the levels in `GET /api/v1/admin/scopes/providers`. Hide controls
absent from the effective list. Without a declaration both collections are empty.

POST JSON under `/api/v1/admin/scopes/management`. Each callback takes two positional arguments, the verified
`AuthPrincipal` and the indicated request. Return the indicated model with the exact tenant and complete path.

| Path | Callback | Request | Result | Required level rule |
| --- | --- | --- | --- | --- |
| /create | create | ScopeCreate | ManagedScope | can_create |
| /rename | rename | ScopeRename | ManagedScope | can_create |
| /grants/list | list_grants | ScopeGrantQuery | ScopeGrantList | can_grant |
| /grants/grant | grant | ScopeGrantTarget | ScopeGrantChange | can_grant |
| /grants/revoke | revoke | ScopeGrantTarget | ScopeGrantChange | can_grant |

Core checks tenant administration and the active tenant. For existing targets supply the full root-to-target
`path` of `ScopeRef` objects. Core checks the level chain, resolves the exact path as the caller and checks the
root mapping. For create, pass `provider_id`, `level`, `parent_path` and `name`. Only a root takes an empty parent
path. Create that root and its tenant association together under the authenticated tenant. Recheck authorization,
including any narrower policy, and ancestry in the extension transaction to prevent races.

Runtime sessions also need a complete, nonempty canonical session path. For all five operations the target
path (the parent path for create) must start with the entire session path. Core rejects ancestors, siblings,
root creation and malformed session paths with 403 `scope_session_hierarchy_forbidden` before calling
the resolver. Direct sign-ins and machine credentials retain their existing tenant-admin checks.
If any resolved segment is disabled, only grant lookup and revocation are allowed. Return the full path
with the disabled flag so an authorized administrator can inspect and remove assignments.

* Your extension decides whether sibling names must be unique. If it requires uniqueness, reject a duplicate
  atomically with `ScopeManagementConflict` (409). Always publish the current integer `revision` in directory
  option metadata. Rename compares the required revision and increments it atomically. Raise
  `ScopeManagementConflict` if the revision is stale. Return the new name, revision and path for either change.
* Resolve `subject` as a human sign-in ID in the tenant's trusted identity namespace. Always refuse ambiguous
  identities. If your extension has a directory of people, refuse unknown identities too. Without a directory,
  you may store a grant before someone first signs in only if you bind it to the configured trusted issuer.
  The grant must never match the same subject from a different issuer.
  Grant and revoke set direct access to true and false respectively. Repeats return `changed=false`.
  Lookup returns `direct` and only the ancestor references that actually confer access in `inherited_from`.
  Respect `limit` (1–100, default 100) and set `truncated` if more remain. Never infer inheritance in the client.
* Recheck current access in the resolver's `resolve_validated_scope_path` on every scoped runtime admission,
  including after revocation. Raise ValueError for lost access. Refresh discovery from the same authority.
  Existing work can finish. Runtime tokens default to 3600 seconds (configured TTL clamped to 60–3600).
* Raise `ScopeManagementDenied` (403) or the conflict above only for definite refusals before commit.

#### Scope write audit and recovery

After authorization and path checks, Core commits `scope.<op>.intent` with the actor, requested target
and a fresh `operation_id` before calling create, rename, grant or revoke. HTTP 503
`scope_write_not_started` means Core could not save intent and never called the extension.
Grant lookup does not write audit events.

Core holds no audit transaction or connection during the extension call. A second commit records
`scope.<op>.outcome` with the same ID. A `completed` outcome includes the validated result and `changed`
(false for repeated grants or revocations). A `refused` or `conflict` outcome records `changed=false`.
An unexpected exception or invalid response records `unconfirmed`. Errors include only the exception type.

HTTP 502 `scope_write_unconfirmed` includes `details.operation_id`. Use it to correlate the two events.
Stage `provider` means the answer was lost or invalid. Stage `audit` means Core could not confirm outcome
persistence. Cancellation or an audit failure can leave only intent. The extension may already have committed.
Check the current directory and extension history before retrying. A missing outcome proves neither success
nor failure.

### Member discovery before runtime exchange

An installation can add the optional `TenantDirectoryProvider` capability to its configured admin auth
provider. Import it and `TenantAccess` from `agentflow_core.extensions`. Existing registration stays the same.
Implement `async def list_tenant_access(self, *, token: str) -> tuple[TenantAccess, ...] | None`.
Verify the bearer independently of the current tenant and load all memberships in one bulk read.
Return `None` for rejected credentials, `()` for no access and raise on outages. Each
`TenantAccess(principal=..., role="member")` (or `"admin"`) carries the same verified issuer and
subject and a distinct canonical `AuthPrincipal.tenant_name`. Supply only the authority for that tenant.
Core sends no selection hints and exposes only `tenant` and `role` through `GET /api/v1/tenants`.
The response sorts `items` by tenant name. Pass `next_cursor` as `cursor` until null. The default and maximum
`limit` are 500. Core slices the verified memberships in memory.

With a tenant directory, both operations require a bearer even in development. For `GET /api/v1/scopes`,
also select a tenant with `x-agentflow-tenant` or `snc-tenant`. Omitting the selection returns 422. Core
rechecks membership before listing scopes. If you send both headers, the values must agree or Core
returns 400 with `identity_header_conflict`.

Without a tenant directory, skip tenant discovery (501). The scopes route accepts a direct human sign-in
and uses its verified tenant, including an OIDC tenant claim or `AGENTFLOW_AUTH_DEFAULT_TENANT`.
A tenant header is optional and must match. Runtime sessions, machine credentials and delegated
principals receive 403. With `DEV_AUTH_BYPASS` enabled, Core uses the development principal when no
bearer is supplied. Otherwise missing credentials return 401.

Declaring typed levels with explicit `can_enter` on every level and at least one `True` opts into member
listing. **Your directory must filter by the verified principal and the active tenant**, even for a forged
parent. Scope IDs are local to that tenant. Core cannot detect a mislabelled record from another tenant.
Omit both `parent_type` and `parent_id` for roots or provide both for direct children. Core checks the
configured provider, level, parent and unique references across the entire result. A bad row fails the batch.
Each member option exposes only `ref`, `parent_ref`, `display_name`, `description` and `disabled`.
For `GET /api/v1/scopes`, `disabled: true` means the member cannot enter that scope but can still list its children.
Keep administrative data in `metadata`, which Core omits from this response.
Only `POST /api/v1/auth/runtime/exchange` and the resolver authorize entry.

Return a stable list or tuple in one set-based lookup. Core makes one directory call and no per-item queries.
The response includes `levels`, the first 500 `items` and `truncated`. This bounds the response count while
allowing a provider to fetch just 501 rows to signal overflow. Core validates every supplied row in memory.
There is no cursor or search. Narrow large directories with parent levels. Never treat a truncated list as complete.

Both routes send `Cache-Control: no-store`. An empty successful list means no visible choices. Errors carry
a `code` of `discovery_signed_out` (401), `discovery_no_access` (403), `request_invalid` (422), `discovery_not_supported` (501, including
legacy or absent directories), or `discovery_unavailable` (503). A missing route on older Core returns 404.
On 503, Core logs `member_access.unavailable` with the stage (`tenant_directory`, `scope_directory` or
`invalid_response`) and exception type. For `ScopeDirectoryLoadingError`, respect the `Retry-After` header
in whole seconds. Core rounds the provider delay up and never returns partial options.

### Transactional scope reference guards

A registered scope resolver can also implement the optional
`TransactionalScopeWriteValidator` protocol from `agentflow_core.extensions`. Core calls
`validate_scope_writes_in_session(session=..., requests=...)` before saving scoped
overrides, resource bindings, or tenant mappings. Each `ScopeWriteRequest` carries
the owner `ScopeRef` and any included/excluded scope IDs in that provider's
namespace. Providers without this capability retain their existing behavior.

Use the supplied tenant `AsyncSession`: acquire shared transaction locks, then
revalidate the complete referenced ancestry. Raise `ValueError` for invalid or
archived scopes, or `PluginProviderUnavailableError` when validation is unavailable.
Never commit, roll back, close the session, or move validation into another
connection. Locks must survive until the caller commits or rolls back.

Core writers that save multiple references can submit the complete batch before
their first write. Core’s internal dispatcher calls the provider method above once per provider in
provider-name order. The provider must order its locks deterministically and
reuse locks for subsequent writes in that transaction; callers must batch first
when multiple scopes could require conflicting lock orders.

This hook alone does not enable archival. A provider's archive operation must
take the corresponding exclusive transaction locks, revalidate its hierarchy,
and check all current core references in the same transaction. Every writer
process and every formal ownership writer must adopt the compatible guard before
archive is enabled. Authorization remains the caller's responsibility.

### Platform model policy

An installation whose platform credentials require provider-specific routing IDs
can contribute those exact specs and replace only the platform catalog/default
selection. The replaced core IDs remain registered, so tenants using their own
provider credentials can still select them explicitly:

```python
from agentflow_core.extensions import AgentFlowAPI
from agentflow_core.extensions.api.llm import ModelSpec

PROFILE_ID = "bedrock/us.vendor.model-profile"


def setup(af: AgentFlowAPI) -> None:
    af.policies.platform_model(
        "customer-bedrock",
        model_specs={
            PROFILE_ID: ModelSpec(
                name="Vendor model profile",
                context_window=200_000,
                provider="bedrock",
                supports_tools=True,
                released_at="2026-01-01",
            )
        },
        platform_model_replacements={
            "bedrock/vendor.direct-model-id": PROFILE_ID,
        },
    )
```

Both sides of every replacement must be registered code-owned model IDs. Model
IDs and replacement sources have one extension owner; duplicate ownership fails
startup. Use this seam only for installation-level platform credentials. Do not
remove direct IDs from the generic registry or use it to constrain tenant BYO
credentials.

### Extension eval environments

Extensions can package named deterministic eval environments without adding their
identifiers to the internal eval endpoint or local dashboard runner. Register
the pack from the extension's explicit callback:

```python
from pathlib import Path

from agentflow_core.extensions import (
    AgentFlowAPI,
    EvalEnvironmentDataset,
    EvalEnvironmentContribution,
)

PACKAGE_ROOT = Path(__file__).resolve().parent


def setup(af: AgentFlowAPI) -> None:
    af.evals.environment(
        EvalEnvironmentContribution(
            name="customer",
            environment_root=PACKAGE_ROOT / "eval_environments" / "customer",
            datasets=(
                EvalEnvironmentDataset(
                    id="customer_smoke",
                    scenario_file=PACKAGE_ROOT / "eval_datasets" / "customer_smoke.json",
                ),
            ),
        )
    )
```

`environment_root` is an absolute packaged directory containing `ENVIRONMENT.json`.
Dataset ids are optional aliases used by the local runner; a scenario file is
optional when the dashboard remains the scenario source. Eval-environment names and
dataset ids are globally unique, and duplicates fail deterministically.

Customer-specific packs may additionally provide typed hooks for environment-key
resolution and reference clock/prompt guidance. Keep these hooks deterministic
and bounded. The descriptor module must remain side-effect-free: migration
discovery imports descriptors but never invokes `setup(af)`, so it cannot
install eval environments or execute their hooks.

An environment interaction mocks only the exact tool name it declares. An
environment may also list `live_tools`: the unmocked tools and sub-agents that
may execute live inside it. Any other unmocked tool call or sub-agent delegation
then fails as a tool error that names the related tools the environment does
answer, and nothing live runs. Without `live_tools`, every other registered tool
follows its ordinary AgentFlow implementation, including its usual credentials,
permissions, approvals, provider calls, and side effects. That mode is not an
egress sandbox: an eval that calls a real tool may make paid provider requests
or change external data. Add an interaction for a tool only when the eval should
replace that tool's real implementation with controlled environment data.

A format 2 interaction marked `"no_match": "empty"` answers a call to its tool
when no other interaction does, including a call whose query matched a rule that
is scoped to other arguments (optionally narrowed with `match_arguments`, such as
`{"action": "search"}`). Declare it on search and list tools with the tool's
empty result. Leave it off exact lookups and writes, so a wrong id or argument
stays an `EVAL_ENVIRONMENT_ARGUMENT_MISMATCH`.

### Extension database migrations

An extension contributes only a packaged Alembic `versions/` directory. AgentFlow
owns the migration environment, database connection, ordering, version tables,
deployment runner, and tenant-provisioning runner; an extension cannot provide an
`env.py` or an arbitrary migration hook. Keep the descriptor module thin and
side-effect-free because migration tasks discover descriptors without invoking
their runtime `setup(af)` callbacks.

Each extension is an independent, single-head lineage. Revision ids must start
with the descriptor id converted to snake case (for example,
`customer_agentflow_0001`). AgentFlow applies core first, then configured
extensions sorted by descriptor id. A failure stops the plan before later
extensions, catalog synchronization, and readiness verification. Deployment
and new-tenant provisioning call this same plan.

AgentFlow derives a private PostgreSQL schema and version table for each
extension. Unqualified Alembic DDL is scoped into that schema. Extension
migrations must not alter core-owned `public` DDL; a documented data transform
may update extension-owned rows in a generic public table. Never move, edit, or
delete historical core migrations when extracting an extension.

Every lineage, core or extension, runs inside the same connection envelope
(`migrations/connection_envelope.py`): the operator's
`AGENTFLOW_MIGRATION_LOCK_TIMEOUT_SECONDS` and
`AGENTFLOW_MIGRATION_STATEMENT_TIMEOUT_SECONDS`, UTC, and one transaction per
revision, so a failed revision rolls back alone and the version table names the
last revision that committed. The extension's schema comes first on the
`search_path`, then `public`.

The `public` DDL rule is enforced at migration time. Before a lineage runs,
AgentFlow snapshots the `public` schema's relations, columns, indexes and
constraints from `pg_catalog`; after each extension revision, inside that
revision's transaction, it compares again. Any difference fails the revision
with `PublicSchemaChangedError` and rolls it back. Inserting or updating rows
in public tables, and foreign keys from extension tables to public tables, are
not DDL on `public` and remain allowed.

Extension revisions do not declare `backward_compatible`. Core revisions must
declare it, and the release rehearsal uses it to decide whether the previous
release can keep serving during an upgrade. Extension lineages are never
treated as rolling-compatible (`pending_revisions` reports `False` for every
extension revision, whatever the file says), so a release that applies an
extension revision always needs the strict maintenance procedure below.

Removing an extension stops checking and advancing its lineage but preserves
its schema, version row, and data so reinstalling can resume safely. Deployment
does not automatically downgrade. Rollback code must tolerate forward schema;
irreversible data downgrades should fail explicitly and use a backup restore.
Run migrations in strict maintenance mode because a failure can leave core or
an earlier extension advanced while a later lineage remains pending. Readiness
requires the exact core head and every configured extension head.

Extension routers are mounted during application lifespan startup, after every
configured extension has registered and before the server accepts requests.
Use `ExtensionApiRouterMount.API_V1` for customer-facing endpoints; AgentFlow
adds the `/api/v1` prefix, so the router must not include it. Use
`ExtensionApiRouterMount.FIXED_PATH` only when an upstream machine or webhook
contract owns the exact path. Fixed-path routers may not smuggle routes under
`/api/v1`. Router ids and mount order are deterministic, and startup rejects
empty/non-HTTP routers plus duplicate or parameter-name-equivalent method/path
contracts before mounting any extension route. The OpenAPI cache is invalidated
after mounting so extension schemas appear in the served contract.

New-agent tool and artifact selections come only from the core template
(`NEW_AGENT_DEFAULT_TOOL_NAMES` in `agentflow_core/tool_catalog.py` and
`NEW_AGENT_DEFAULT_ARTIFACT_TYPES` in `agentflow_core/agents/new_agent_template.py`);
extensions do not contribute them.

Catalog exposure policy is process-wide and additive across configured
extensions. `register_catalog_exposure_policy(policy_id=..., hidden_tools=...,
hidden_artifacts=...)` removes exact names from client configuration and
discovery views without disabling their runtime registrations. Existing active
assignments remain executable and are automatically carried through replacement
updates that contain only the visible selections. A hidden name cannot be newly
assigned through tool or artifact configuration endpoints; direct catalog reads
and mutations treat it as absent. Runtime registries, execution schemas, and
artifact parsing remain inclusive. `GET /api/v1/artifact-types?include_unavailable=true` returns unavailable types to
every caller, and `include_archived=true` adds deleted types (`archived: true`, one per name) so saved
artifacts still render; catalog-hidden types are not returned.

Policy ids use stable lowercase dot/dash identifiers. Re-registering the exact
same id and sets is idempotent; reusing an id with different sets fails startup.
Different policy ids combine by set union, so overlap is harmless. Exact resource
names are validated but need not exist in the current process: unknown names are
inert by design, allowing an extension and core to roll forward or back in either
order. A policy must hide at least one resource, and duplicate names within one
registration are rejected.

Extensions that own a client used by `@depends_on_client(...)` contribute its
`BaseClientSingleton` through `register_client(...)`. AgentFlow
records that ownership during extension registration and applies it only after
all built-in tool modules have loaded, so a later import cannot silently
reclaim the client name. Re-registering the same object is idempotent; two
extension owners for one client name fail startup deterministically.

Scheduled-job contributions are deterministic code ownership, not arbitrary
lifecycle hooks. AgentFlow validates their exact five-field cron and IANA
timezone, rejects duplicate or built-in job types, seeds the job through normal
tenant bootstrap, and binds the async handler during worker startup. Existing
tenant rows remain operator-owned and are not overwritten. Removing an extension
leaves its job rows intact but excludes them from worker claims while no handler
is registered; reinstalling the extension resumes them.

At most one extension may register a request user-profile provider. The async
provider returns the immutable `RequestUserProfile` model or `None`; AgentFlow
continues with empty profile enrichment when no provider is registered or when
the provider fails.

Workflow-event and shared-integration providers are also single-owner runtime
contracts. AgentFlow core does not install implementations for either contract;
an installation that needs these capabilities must register providers through a
configured extension. A second extension provider remains a startup error, so
module ordering never silently selects an owner.

This is a breaking ownership change for installations that previously relied on
the built-in GraphQL fallbacks. Such installations must deploy an extension that
registers both providers before invoking shared-integration or external-event
operations; otherwise the runtime raises the corresponding explicit
provider-unavailable error.

An extension whose tools use a different connection from a core transport must register its availability owner
through `agentflow_core.extensions.api.integrations.register_integration_availability_resolver`. Its optional
`dependency_resolver(tenant_id, dependency, authenticated_principal)` returns the existing exact
`ToolIntegrationDependencyAvailability` contract and takes precedence over native availability, including when it
reports unavailable. An installed bot, for example, cannot satisfy a requester-owned connection. Preserve the
requested provider, capability, required flag, and visibility; return no credential material.

Integration-level and capability-level callbacks can share their bounded lookup with
`resolve_request_cached_integration_availability`. Use an owner-namespaced cache key including the tenant and
canonical requester ID. Core preserves the request/evaluation lifetime and cancellation of shared in-flight work;
do not use a process-wide grant cache or key user grants by tenant alone. Existing integrations without a registered
dependency owner retain their declared availability behavior.

A managed key-pair integration can also own its provisioning behavior. Register
its `IntegrationManifest` first, then register exactly one
`NativeIntegrationProvisioner` under the same exact integration id. The
provisioner implements only `get_state(tenant_id)`, `install(tenant_id)`, and
`test_connection(tenant_id)` and returns the corresponding typed result models
exported by `agentflow_core.extensions`. Duplicate ownership fails registration;
calling a known native manifest without a provisioner produces an explicit
not-found error. Provisioners do not receive application lifecycle or arbitrary
router hooks.

At startup, AgentFlow registers built-in agents, validates all configured
descriptors, calls each extension's registration callback once, validates the
combined agent and provider registries, discovers tools and content, validates
combined default assignments and integration probes,
and then runs the existing tenant convergence. Lifespan startup mounts the
already-validated extension routers before serving. Duplicate agent, tool,
provider, integration, probe, router, or readiness identifiers fail startup.
Readiness checks must be synchronous, side-effect-free configuration checks;
failures are redacted before they reach startup diagnostics.

Only one workflow-event provider may be registered, and a second provider fails
startup deterministically. The provider owns three remote operations: fetch the
event catalog, arm an external event wait, and cancel that wait. Timer- and
date-backed goal waits do not require a provider; attempts to list or arm
external event waits fail explicitly when no provider is configured. An
installation supplies these implementations through its configured extension.

### External content

Put customer content under the descriptor's `content_root` with this shape:

```
my_app/content/
  prompts/
    static/
      my_fiscal_year/PROMPT.md
    dynamic/
      my_live_context/PROMPT.py
  artifacts/
    my_custom_type/ARTIFACT.py
  skills/
    my_playbook/SKILL.md
  knowledge_bases/
    public_documentation/KB.yaml
  mentions/
    MENTIONS.py
  entity_resolvers/
    my_system.py
```

Only the installation baseline has a separate path setting:

```bash
export AGENTFLOW_BASE_CONTENT_PATHS=/abs/path/to/defaults/content
```

Base content loads before AgentFlow's generic built-ins for named content, so it
can replace prompts, artifacts, skills, and KB templates by using the same folder
name. Descriptor-owned extension content loads after the effective base and can
add content. A collision with base/framework/pack content still warns and keeps
the earlier definition. Distinct filesystem extension sources declaring the same
prompt, artifact, skill, KB-template or mention name fail discovery instead of
silently losing one declaration. Re-importing the same source is idempotent;
duplicate canonical skill names inside one root also fail. Source provenance is
private registry metadata and does not add client or persisted catalog fields.
An unsuccessful mention-module import restores its definitions/providers and
clears its module entry, so correcting the declaration permits a clean retry.
Entity resolver modules are imported for `@entity_resolver(...)` side
effects from `entity_resolvers/`; duplicate resolver systems remain invalid. A
content root that contains `context/resolvers/` fails at startup; rename the
folder to `entity_resolvers/`.

---

## Declaring administrator settings

Keep the declaration in your package and pass the same object to both public functions.

```python
from agentflow_core.extensions import AgentFlowAPI, SettingsField, SettingsSection, read_settings

sync = SettingsSection(
    "crm_sync",
    "CRM sync",
    (
        SettingsField("frequency", "How often", "choice", options=("hourly", "daily"), default="daily"),
        SettingsField("key", "API key", "secret"),
    ),
    allow_scopes=True,
)


def setup(af: AgentFlowAPI) -> None:
    af.settings.section(sync)


async def frequency() -> str:
    values = await read_settings(sync)
    return values["frequency"]
```

Use unique lowercase snake-case names. Core reserves `budget`. Field kinds are `text`, `long_text`,
`number`, `boolean`, `choice`, `multiple` and `secret`. Supply a tuple of distinct strings for choices
and a tuple for a multiple-choice default. Secret defaults are forbidden. Missing fields without a default
are absent. Treat the returned dictionary as sensitive. Never log it or return it from an endpoint.

Reads require a tenant already bound to the request or task. For scoped settings, pass the trusted resolved
root-to-leaf tuple of `ScopeRef` objects as `path=`. Never forward a client-supplied path. Core merges defaults,
tenant settings and then each scope in order using the usual scoped configuration merge. Later values replace
earlier ones, including lists. Sections without `allow_scopes=True` always read tenant values. Work already
holding a dictionary retains that snapshot. Each fresh read sees committed settings and rejects invalid data.

Tenant administrators use **Agent Configuration → Extension settings**. Select the tenant or an allowed
scope using the workspace switcher. Reset removes that level's value. A blank password keeps the saved
secret. Clearing it explicitly removes the local credential on save. Concurrent edits require a reload.
Saving at a scope uses the configuration store. It revokes existing runtime sessions whose path contains
that scope, including sessions below it. People using those sessions must re-enter. A runtime session with
configuration permission can manage its own scope and descendants only.

A changed declaration can leave invalid saved values. Correct or reset the indicated fields before saving.
Core ignores fields the extension no longer declares on reads and keeps their stored data during other
edits. Administrators can explicitly remove them. Clearing a scope's entire configuration also deletes
its credential bundles for registered sections in the same transaction.
Removing the extension hides the form and retains the override and encrypted workspace credential. Reinstall
with the same extension ID, section and field names to use them again. Clear credentials before uninstalling
if they should be deleted.

## Test an extension without a database

Import `check_extension` from `agentflow_core.extensions.api.testing`. Pass the same dotted descriptor module
you would put in `AGENTFLOW_EXTENSION_MODULES`. The module and its dependencies must be importable in
your Python environment. The [generated Hello test](../examples/hello_extension/tests/test_extension.py) checks
each declaration by name:

```python
import pytest

from agentflow_core.extensions.api.testing import check_extension


@pytest.fixture(scope="module")
def result():
    return check_extension("hello_extension.extension")


def test_extension(result):
    assert not result.warnings, result.summary
    assert "HelloAgent" in result.names("agent")
    assert "hello_greet" in result.names("tool")
    assert "hello_role" in result.names("prompt")


def test_formal_greeting(result):
    assert "hello-greeting" in result.names("skill")


def test_greeting_card(result):
    assert result.artifact_view("hello_card").example_data == {"message": "Hello, Sam!"}


def test_website_template(result):
    assert "hello_docs" in result.names("KB template")
```

With the Hello package on your Python path, this runs the same offline composition and validation as
`python -m agentflow_core.bootstrap.check_extensions`. Each call starts a fresh interpreter and discards it
on success, error or timeout. Reuse the result for several assertions.

- `result.scope_levels("places")` gives the ordered typed `ScopeLevel` declarations for a directory.
  Only hierarchies declared entirely with `ScopeLevel` objects are returned. An empty tuple means there
  is no typed hierarchy, including when levels are missing or declared as plain dictionaries.
  This checks the hierarchy and rule flags. It does not exercise requests or authorize anyone.
- `result.settings_section("greetings")` gives the registered schema and defaults. Persisted values
  require a tenant database.
- `result.artifact_view("hello_card")` gives the validated `mdx_source` and `example_data`.
- `result.names("tool")` gives the sorted names this extension added of one kind. The kinds are the ones the
  summary counts, such as `"agent"`, `"prompt"`, `"skill"`, `"artifact"` and `"KB template"`. A kind with nothing
  added gives an empty tuple.
  Use a browser to check the rendered layout.
- Missing names raise `KeyError`. Read `result.summary` for the full startup report and
  `result.warnings` for version and provider warnings, unused declarations and replacements. A failed check raises `ExtensionCheckError`.

Use `providers={"scope_directory": "places"}` to select a provider for this check. The other keys
are `scope_resolver`, `tenant_mapping`, `admin_auth`, `machine_auth` and `runtime_auth`. No provider is selected
automatically from the extension's declarations.

**Run only trusted extensions.** The child runs the extension's own code and is not a sandbox.
It runs in a temporary directory, with Core's dotenv search disabled, the current Python import paths
and only the Windows system directory variables inherited by default. Use `pass_env=("DEMO_REGION",)`
to forward specific variables by name. No `DATABASE_URL` is needed. The timeout defaults to 90 seconds.
Pass `timeout=180` for a slower environment. Keep registration and readiness checks independent of
external services if you want the check to work offline.

## Verifying changes

```bash
# Scaffold a starting point
uv run python scripts/new_content.py artifact schedule_followup --agent MainAgent

# Text table of everything MainAgent sees
uv run python agentflow_core/scripts/inspect_agent.py MainAgent

# Same data as JSON (same shape as GET /api/v1/agents/MainAgent/manifest)
uv run python agentflow_core/scripts/inspect_agent.py MainAgent --json

# Full test + snapshot suite
uv run pytest tests/unit -m "not real_api and not live" --no-cov
```

Startup emits a one-line summary log:

```
[startup] Content discovered — prompts: 21 (14 static, 7 dynamic), artifacts: 11, skills: 8, KB templates: 6.
```

Any `agents=[...]`, `default_agents`, sub-agent `parents=`, or extension default/relationship target that doesn't match a registered agent fails startup and tenant bootstrap; prompt, skill, artifact and KB-template targets include a did-you-mean suggestion. Invalid descriptor content roots fail extension loading before discovery. Invalid configured `AGENTFLOW_BASE_CONTENT_PATHS` entries fail fast because base content defines the installation baseline.


### Installation-wide tool restrictions

Register `register_tool_runtime_policy("installation-tools", disabled_tools={"tool_name"})`
from `agentflow_core.extensions` in the extension registration callback to prevent exact tool names
from being offered to models or executed throughout that installation. Policies are additive;
an assignment or request-scoped allow cannot override a disabled tool. Other installations are
unaffected. Names may refer to tools introduced by a future core release.

The restriction is checked when preparing each model request, before chat dispatch, and at
`Tool.run`, including queued execution. Cached agents and existing assignments remain subject
to it. Rejected execution raises a non-retryable `ToolExecutionError` with
`error_type="TOOL_DISABLED_BY_POLICY"` before tool side effects. No assignment migration is needed.
This policy does not change catalog visibility, artifact history, or sub-agent availability.
`register_catalog_exposure_policy` continues to control catalog presentation only.

### Scoped machine runtime sessions

After verifying a service credential and authorizing its tenant and full directory
ancestry, an extension can call the supported in-process issuance API:

```python
from agentflow_core.extensions import MachineRuntimeSessionRequest, PrincipalRef, issue_machine_runtime_session

session = await issue_machine_runtime_session(
    MachineRuntimeSessionRequest(
        identity=PrincipalRef(
            provider=verified_identity_provider,
            issuer=verified_issuer,
            subject=verified_service_subject,
            kind="service",
        ),
        tenant_name=authorized_tenant,
        scope_path=validated_scope_path,
        grants=("agentflow:conversations",),
        lifetime_seconds=300,
        client_id=verified_client_id,
    )
)
# session.accessToken, session.expiresAt (actual epoch seconds), session.tenant
client_response = session.model_dump(mode="json")  # filtered scopedContext; no server authority
```

This is a trusted extension boundary, not a credential verifier. The extension
must derive the hierarchy from its authorized directory, never caller headers.
The identity provider/issuer/subject must match the existing service credential
identity to preserve conversation ownership; the scope directory may have a
different provider. No delegation or conversation ownership updates occur.

Grants must be explicit and nonempty. Deployment-wide session scope defaults do
not apply to machines. Positive requested lifetimes are capped at 300 seconds.
`RUNTIME_SCOPE_PARTITIONING_ENABLED` must be active. Core resolves the same scoped
configuration, knowledge-base bindings and budget context used by runtime chat,
then persists the existing generation-fenced snapshot before signing a token.
Resolution or persistence failures raise `RuntimeSessionError` and issue no token.
The result's `scopedContext` is the same filtered client projection used by the
built-in exchange adapter. `session.model_dump(mode="json")` and
`session.model_dump_json()` exclude `server_scoped_context`, which contains
sensitive server-only principal, tenant mapping, budget and provider context.
Use those serializers for responses; never serialize `__dict__` or return
`server_scoped_context` to clients. The serialized response includes the bearer
token and is intended only for its authorized recipient.

Use the returned bearer token with existing runtime APIs. Authentication restores
the client identity, scope path, effective settings and budget context. Generic
`POST /api/v1/auth/runtime/refresh` returns 403 for machines; they must re-exchange
through their external credential provider. User exchange/refresh and Bridge
exchange retain their existing request and response contracts.

Machine grants retain existing endpoint semantics. In particular,
`agentflow:agent:chat` authorizes machine chat execution, where machine principals
can set `tool_approval_policies`, including `"never"` to disable approval for
all enabled tools in that turn. The approval override currently checks machine
principal type, with no separate approval capability. Legacy machine tokens with
the same chat grant already have this authority; scoped session issuance does not
add a permission or change that gate. `agentflow:conversations` alone cannot
enter chat and does not grant this execution authority. Extensions must treat
machine chat grants as workflow-trust authority. Separating chat from approval
overrides requires a product decision and a coordinated authorization change.

The explicit-grant and active-partition requirements also apply to machine/service
principals returned by runtime-auth providers through generic exchange. Empty
grants are rejected with 403; disabled partition enforcement is rejected with 503.
These are intentional fail-closed restrictions. User/admin exchange retains its
existing defaults and does not require machine partition enforcement.

Each machine issuance uses a fresh, core-generated session family. Reuse the
issued token until near expiry instead of issuing one per API request. Expiry
prevents authentication but does not itself remove stored rows. Each issuance
adds a generation row, a snapshot, and one scope-member row per ancestry node;
without cleanup, storage grows with cumulative issuance and ancestry depth.
The existing `delete_expired_runtime_sessions_in_session` helper removes bounded
pages of expired snapshots and unreferenced expired families (scope members
cascade), but no production caller currently schedules it. Cleanup ownership,
capacity monitoring and cadence need a separate operational decision before
high-volume adoption; ES-384 adds no worker or schedule.

A stable family is not a storage-only optimization: issuing into the same
principal/family advances its generation and invalidates older sessions. Reusing
one family across accounts would revoke unrelated account sessions for the same
service. A future reuse contract must isolate tenant, service identity and account
and define concurrent-session behavior. This API intentionally accepts no
caller-selected family. Family reuse alone would not remove old snapshots.

### Public-fetch host policy

In `setup(af)`, trusted extensions may call `af.policies.public_fetch(domain, user_agent=..., before_request=...)`. The domain and its subdomains have one non-overlapping owner. Shared SSRF-safe public fetches resolve the identity and await the optional access callback independently on every validated redirect hop; the identity is never forwarded to an unrelated host. Contact addresses belong in installation code, never agent prompts or tenant-user personalization.

An access callback may raise `PublicFetchPolicyError` with code `RATE_LIMITED` or `FETCH_UNAVAILABLE` and an explicit retryable flag. The URL reader retains that failure per page, so other readable pages remain usable. Extensions own any cross-process coordination; a local process lock cannot guarantee a service-wide quota.


Agent implementation discovery is installation composition: `AGENTFLOW_AGENT_PACKAGES` is an ordered,
comma-separated list of importable Python packages (default `agents`). The API and cold workers both load
configured extensions first, then call each package's required synchronous `register_agent_implementations()` entrypoint (which returns `None`).
The default `agents` entrypoint uses generic decorated-class discovery and contributes its assignment manifest
through the same registry used by extensions.
An explicitly empty value selects extension-only registration; an unknown package or module import failure
stops bootstrap. No package is silently skipped, and a completed composition must contain an implementation.
Extension callbacks may register agents directly without adding a package to this list. Repeated factory loads
reuse the completed composition. Bundled `agentflow_core.bundled.agents.register_agent_implementations()` remains a direct content
entrypoint using the same generic discovery.

Rule `LAYER-1/bundled-content` rejects reusable framework imports of bundled content. Its remaining exceptions
are counted in `verification/rules_baseline.json`, each one `source -> target` edge with its reason in
`rules/layer_1_import_layering.py` (two first-party composition adapters today), never a whole-module exemption.
This ratchet does not claim that every framework package is cycle-free. `scripts/check_import_contracts.py` adds the other layer contracts (config is a
leaf, foundation packages never reach the database, endpoints never import SQLAlchemy, only
`agentflow_core.observability` imports the Datadog SDKs), each with its own shrink-only edge baseline.


`AGENTFLOW_TOOL_PACKAGES` selects optional installation tool modules/packages (comma-separated, default `tools`).
The eight required conversation, cached-result, attachment and mention tools are engine-owned under
`agentflow_core/first_party/builtins` and always load through the existing tool discovery pipeline. An explicitly empty
value selects descriptor-contributed tools plus those required primitives. Missing configured modules fail startup.

`AGENTFLOW_DEFAULT_CONTENT_ENABLED=false` disables optional shipped filesystem content and default first-party
content roots. It preserves required execution/resource-catalog prompt contracts under `agentflow_core/prompts/builtins`,
including invocation instructions. Base roots still load before engine contracts, and descriptor content still
loads after them. `AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED` controls separate content packs.
A descriptor-only host sets both package lists empty, disables optional default content and packs, and explicitly
configures its extension modules. Its agents retain the same required kernel-tool authority and prompt validation.
The API can boot in `AGENTFLOW_ALLOW_NO_DATABASE` mode with health200 and readiness503; its lifecycle still requires
budget Redis. A migrated tenant can bootstrap and load such an agent without importing top-level bundled packages.
## Installation tenant discovery

An installation can configure `AGENTFLOW_TENANT_DISCOVERY_PROVIDER=your_extension.tenants:discover`
to supply its active tenant roster. The callable implements
`agentflow_core.extensions.tenant_discovery.TenantDiscoveryProvider`: it accepts the environment mapping and returns
a list of unique, exact tenant names. Reads must be bounded, read-only, and raise when no fresh authoritative
roster is available. Core imports this callable directly; migration discovery does not register HTTP routers.
The module path is trusted deployment configuration, like an extension package name; never derive it from
request headers, tenant settings or agent input. Install the provider package and configure the same resolver
on API, migration and worker processes before relying on shared discovery.

The explicit `TENANT` operation target takes precedence, allowing provisioning and single-database migrations.
Otherwise the provider is exclusive with `TENANT_NAMES` and `TENANT_DATABASES`. Without a provider, existing
explicit-list and PostgreSQL catalog discovery apply. A provider failure never falls back to catalog discovery.
Single-tenant local installations need no provider or AWS dependency.

Migrations, fleet readiness, general workers, and Slack workers use the shared resolver. Readiness still verifies
the selected databases' migration catalog evidence; admission alone cannot make an unmigrated database ready.
General workers use only the provider's discovered roster, pause new polling after a failed refresh, and do not
reintroduce removed tenants from initialized connection pools. Discovery refreshes every 60 seconds; work already
in flight is not revoked by a roster change. Provider caching adds its documented freshness interval.
Pausing after an expired/unavailable authoritative roster is intentional: retaining old membership could keep
polling a tenant whose admission was removed. Restore the provider's healthy authoritative read to resume;
do not switch to catalog fallback. Unconfigured discovery retains its existing last-good refresh behavior.
