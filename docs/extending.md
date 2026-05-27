# Extending AgentFlow

Every piece of content an agent consumes lives in one of four top-level
directories, and every addition is a single folder. The pattern is the same
whether you're adding static guidance, a live-data block, a structured output
type, or a playbook:

```
prompts/static/<name>/PROMPT.md      # static prompt block (markdown + YAML frontmatter)
prompts/dynamic/<name>/PROMPT.py     # dynamic prompt block (@prompt_block async fn)
artifacts/<type>/ARTIFACT.py         # structured output the LLM emits (@artifact fn)
skills/<name>/SKILL.md               # on-demand playbook loaded by the agent
knowledge_bases/<name>/KB.yaml       # code-managed KB template or seed recipe
```

Folder name = canonical identifier. Template folders (`prompts/static/_template/`,
`prompts/dynamic/_template/`, `artifacts/_template/`, `skills/_template/`,
`knowledge_bases/_template/`) exist as copy-starting-points.

---

## Adding a static prompt block

Drop a folder in `prompts/static/` with a `PROMPT.md` inside:

```
prompts/static/fiscal_year/PROMPT.md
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

That's it. At startup, discovery registers the block. `uv run python scripts/inspect_agent.py MainAgent` shows it. To pin render order (when it matters — e.g. identity blocks go before instructions), prefix the folder with a number: `prompts/15-fiscal_year/`. The number is stripped from the name but sets the `order` field.

## Adding a dynamic prompt block

When the block needs code — fetching live data, varying by agent — use a `PROMPT.py`:

```
prompts/dynamic/active_deals/PROMPT.py
```

```python
from framework.prompts.block_registry import prompt_block
from framework.context.tool_context import get_user_id


@prompt_block(name="active_deals", agent=["MainAgent"], tier="session", ttl=300)
async def render() -> str:
    user_id = get_user_id()
    if not user_id:
        return ""
    deals = await _fetch_top_deals(user_id)
    return f"<active_deals>{deals}</active_deals>"


async def _fetch_top_deals(user_id: str) -> str:
    ...
```

Convention: the decorated function is named `render`, and `name=` matches the folder name. Naming the block explicitly means the decorator still works correctly when the module is imported directly (e.g. in a test) — there's no filesystem-discovery magic to rely on. `tier="session"` with `ttl=` means the result is cached per `{tenant, user, agent, block}` and rebuilt when stale.

If you need per-agent variation, add an `agent_name: str` parameter — the framework detects it via `inspect.signature` and passes the current agent's name at build time.

## Adding an artifact type

Drop a folder in `artifacts/` with an `ARTIFACT.py`:

```
artifacts/schedule_followup/ARTIFACT.py
```

```python
from framework.artifacts import ProgressPhrase, StateAction, artifact


@artifact(
    type="schedule_followup",        # must match the folder name
    label="Follow-up",
    icon="clock",
    agent=["MainAgent"],
    actions={"scheduled": StateAction(timestamp_key="scheduled_at")},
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
- **Streaming hints** — `stream_progress` emits declared `ProgressPhrase` statuses while generation runs, `stream_result` controls partial result persistence, and `auto_open` controls when the frontend may open the artifact surface.
- **Teaching prompt** — use a sibling `PROMPT.md` for longer instructions, or the summarizer docstring for short guidance. The `available_artifacts` catalog block renders these for the selected artifact types.
- **Function body** — the summarizer. Called by the streaming middleware and context writer to produce compact dict previews.

The framework wires the rest: the streaming middleware auto-parses the new XML tag, the `/api/v1/artifacts/types` endpoint reflects the new type, the agent's system prompt gets the artifact catalog, and `inspect_agent MainAgent` lists the artifact.

What stays manual (by design — domain business logic):
- HTTP handlers for user-initiated actions (e.g. `POST /api/v1/artifacts/{id}/action`) live in `app/endpoints/artifacts.py`.
- Frontend UI rendering.

## Adding a skill

Skills are long-form playbooks loaded on demand (not always-injected into the prompt). Same folder pattern:

```
skills/qbr-prep/SKILL.md
```

```markdown
---
agents: [MainAgent]
description: How to prepare for a customer QBR
---

# QBR Prep Playbook
...
```

The catalog of available skills is injected into the system prompt via the `available_skills` block. When the LLM decides a skill is relevant, it calls `load_skill("qbr-prep")` and receives the full playbook body.

## Adding a tool

Decorate a function under `tools/<domain>/`:

```python
from framework import tool


@tool(agent="MainAgent", auth="service", supports_async=True)
async def enrich_account(account_id: str) -> dict:
    ...
```

`auth` is the developer-facing execution contract: `user` requires the active request bearer token, `service` uses service/client/provider credentials, and `internal` uses tenant/user context plus `INTERNAL_API_TOKEN`. Omit it when a tool has no declared auth policy. Set `supports_async=True` only for tools that can safely run through the background worker; only those tools expose the framework-owned `blocking` control to the LLM.

## Adding a code-managed KB template

Tenant-created KBs are DB/API owned. Use a KB template when you want a repeatable product seed, demo KB, or customer onboarding recipe:

```yaml
schema_version: 1
kind: knowledge_base_template
template_only: true
name: Customer Website
description: Public website content for a customer tenant.
agents: [MainAgent]
source:
  type: website
  url_from: tenant.website_url
  crawl:
    max_depth: 3
    max_pages: 20
    delay_seconds: 1.0
defaults:
  group: Customer
  icon: web-crawl
  chunking:
    strategy: html
    chunk_size: 1200
    overlap_percentage: 0.125
```

`template_only: true` exposes the recipe to tooling/UI without auto-creating a KB. Concrete system seeds add a stable `id`, optional `tenants: [...]`, and a concrete `source.path` or `source.url`; bootstrap syncs those into the tenant DB and assigns them to the listed agents. Dynamic bindings such as `tenant.website_url` are resolved by onboarding/UI flows, not by developers editing YAML per tenant.

---

## Customer / external extension

A tenant or external package ships its own content without editing framework source. Put content at any filesystem path with the same shape:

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
    customer_website/KB.yaml
  entity_resolvers/
    my_system.py
```

Set the env var:

```bash
export ADDITIONAL_CONTENT_PATHS=/abs/path/to/my_app/content
```

(Comma-separated for multiple roots.) Framework content loads first, customer content layers on top. Duplicate names produce a WARN log and the customer entry is skipped for named content — prompts, artifacts, skills, and KB templates are all first-wins. Entity resolver modules are imported for `@entity_resolver(...)` side effects from either `entity_resolvers/` or `context/resolvers/`.

---

## Verifying changes

```bash
# Scaffold a starting point
uv run python scripts/new_content.py artifact schedule_followup --agent MainAgent

# Text table of everything MainAgent sees
uv run python scripts/inspect_agent.py MainAgent

# Same data as JSON (same shape as GET /api/v1/agents/MainAgent/manifest)
uv run python scripts/inspect_agent.py MainAgent --json

# Full test + snapshot suite
uv run python tests/runners/unified_test_runner.py --profile quick
```

Startup emits a one-line summary log:

```
[startup] Content discovered — prompts: 21 (14 static, 7 dynamic), artifacts: 11, skills: 8, KB templates: 6. Validation: OK.
```

Any `agent=[...]` target that doesn't match a registered agent surfaces as a `[validation]` WARN with a did-you-mean suggestion. Invalid `ADDITIONAL_CONTENT_PATHS` entries and empty customer content roots are reported through the same startup validation summary; strict discovery mode turns these warnings into startup failures.
