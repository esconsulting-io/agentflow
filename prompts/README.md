# prompts/

This directory contains optional installation static and dynamic prompt blocks. Required execution and resource
catalog blocks live under `framework/prompts/builtins/`; the same discovery pipeline preserves base-content
overrides before engine contracts and optional installation content. The direct, delegated and child-delegation
instructions live in `framework/prompts/builtins/invocation/`. The runtime
selects them using the invocation mode and assigned children, then supplies the configured turn limit.
The skill, artifact, and knowledge-base catalog blocks keep their model-facing guidance beside `PROMPT.py` in
`instructions.md`. The knowledge-base block also has `document_access.md` for runs with document access.
The live agent and Prompt Builder preview use the same text and XML renderer.

Invocation instructions remain runtime-owned: direct/delegated selection follows the actual invocation position,
child guidance follows assigned children, and both modes state the agent's configured tool-turn limit, which is part
of the frozen prompt's configuration digest. The closing tool-calling requests of a run add a transient countdown
note. They are not optional Prompt Builder assignments. Making them ordinary selectable blocks could duplicate a
mode or give a delegated child the direct-user protocol. Edit their packaged Markdown in source and review it with
the invocation tests. The complete Prompt Builder preview accepts an invocation mode and calls the same
system-message renderer, so these instructions remain inspectable alongside tenant blocks. Execution provenance
records the rendered runtime segments. Identity XML is request data, while response shaping is edited through the
agent's typed voice/style/verbosity settings; neither is an independent editable prompt body.

## Quickstart — adding a block in four steps

1. **Decide static vs dynamic** (see the next section).
2. **Create the folder** under the matching subtree:
   - Static: `prompts/static/<your_block_name>/`
   - Dynamic: `prompts/dynamic/<your_block_name>/`
   - Copy `prompts/static/_template/` or `prompts/dynamic/_template/` to start.
3. **Write the block:**
   - Static — `PROMPT.md`: YAML frontmatter (`category`, `description`, and
     optional exact `agents`) followed by the body the LLM should see.
   - Dynamic — `PROMPT.py`: an async `render()` decorated with
     `@prompt_block(...)` that returns a `str` (or raises `PromptBlockEmpty`).
4. **Restart the server** so discovery picks up the new folder. The block
   registers under its folder name and surfaces in
   `uv run python scripts/inspect_agent.py <AgentName>`.

## Static vs dynamic — when to use which

| Block kind | Use when… | File |
|---|---|---|
| **Static** | The text never changes between requests (instructions, role, output format, tool-usage rules). | `PROMPT.md` |
| **Dynamic** | The text depends on per-request data (the user's CRM profile, available skills, tenant company overview). | `PROMPT.py` |

Rule of thumb: if the block reads a contextvar, hits the database, or calls
GraphQL, it's dynamic. Otherwise it's static.

## Folder layout

```
prompts/
  static/
    10-soul/PROMPT.md           # numbered: agent prompt-render order
    20-role/PROMPT.md
    30-constitution/PROMPT.md
    ...
    _template/PROMPT.md         # copy-starter, skipped by discovery
  dynamic/
    company_context/PROMPT.py  # async builder, no numeric prefix
    user_memory/PROMPT.py
    goal_guidance/PROMPT.py
    ...
    _template/PROMPT.py         # copy-starter
  README.md                     # this file
```

Subfolders that start with `_` (or `.`) are skipped — that's how the
copy-starters live alongside real blocks without registering.

## `@prompt_block` parameter reference

| Parameter | Type | Default | What it controls |
|---|---|---|---|
| `name` | `str \| None` | folder name | Canonical identifier; XML wrap tag. |
| `agents` | `list[str] \| None` | `None` (all) | Exact agent names this block targets. List form only; omit for all agents. |
| `ttl` | `int \| None` | 300 | Per-block cache lifetime, seconds. |
| `category` | `"core" \| "capabilities" \| "context"` | `"context"` | Surface bucket in the prompt-config UI. |
| `order` | `int \| None` | folder prefix | Render position. Smaller = earlier. |
| `message` | `"system" \| "user"` | derived from `scope` | Which model message the rendered text lands on. |
| `mode` | `"cached" \| "real_time"` | derived from `scope` | Whether the per-block cache is consulted. |
| `scope` | `"conversation" \| "turn"` | `"conversation"` | Sets sane defaults for `message` and `mode`. |
| `tags` | `list[str]` | `[]` | Free-form labels (e.g. `["reminder"]` routes to user-turn reminders). |
| `description` | `str` | docstring | One-line summary shown in `/manifest` and inspect CLI. |
| `no_cache` | `bool` | `False` | Bypass the per-block cache entirely. Mutually exclusive with `scope_key`. |
| `supports_evaluation` | `bool` | `False` | Allows the dynamic builder to run in an evaluation environment. |
| `scope_key` | `() -> str` | `None` | Cache key suffix for blocks whose output varies with a request-scoped contextvar. |
| `configurable` | `bool` | `False` | Surface in the prompt-config UI so admins can toggle per agent. |
| `cache_scope` | `"user" \| "tenant"` | `"user"` | Whether cached output is user-specific or shared for the tenant. |
| `agent_cache_scope` | `"agent" \| "shared"` | `"agent"` | Whether cached output is agent-specific or shared across agents. |

`message`, `mode`, and `scope` move together — set `scope` and the other two
auto-derive sensibly. Override only when you need a non-default combination.

`static_block(name, content, *, agents=..., category=..., order=..., description=...)`
takes the same `agents`, `category`, `order`, `description` parameters.

Do not pass `agents=[]`; it is rejected because it reads as "no agents." Omit
`agents` for all-agent blocks. Use an explicit list only for blocks that are
intentionally scoped to exact agent names. Do not copy the full current roster
to mean "all agents"; that creates drift when the roster changes.

## Numeric prefix rubric (static blocks)

The render order of static blocks is the digit prefix on the folder name. The
prefix is stripped from the canonical block name and used as the `order=`
value automatically. Use these bands so authors don't guess:

| Range | Purpose | Examples |
|---|---|---|
| `10-29` | Identity | `10-soul`, `20-role` |
| `30-49` | Behaviour | `30-constitution`, `40-communication` |
| `50-69` | Task framing | `50-execution_protocol`, `60-answer_format` |
| `70-89` | Output guidance | `70-tool_guidance`, `75-action_guidance`, `80-cached_results`, `85-mentions`, `87-citations` |
| `90-99` | Chrome | `99-ui_core` |

Pick a number inside the band that matches the block's purpose. Adjacent
numbers (e.g. `26-`, `27-`) are fine; the only constraint is uniqueness within
a subtree.

## Empty state

A dynamic builder that has nothing to say for the current request raises
`PromptBlockEmpty`:

```python
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block


@prompt_block(name="my_block", agents=["MainAgent"], ttl=300)
async def render() -> str:
    if not _has_data():
        raise PromptBlockEmpty()
    return _render()
```

The block is omitted from the rendered prompt. For cacheable blocks an empty
entry is written so the next request short-circuits without re-running the
builder. Returning an empty string has the same effect; raising the exception
is preferred because it makes the intent explicit.

`SkipPromptBlockCache(content, reason=...)` is different: the rendered body
is used in this turn but **not cached** — for narrow transient-degradation
states (a partial GraphQL failure, etc.) where a healthy follow-up request
should rebuild from scratch instead of replaying the degraded body.

## Caching

Dynamic blocks are cached per-tenant per-user per-agent under the block name.
Three knobs steer behaviour:

- `ttl=` — seconds the cached entry stays warm. Defaults to 300, capped at 3600.
- `no_cache=True` — bypass the cache entirely. Use only for blocks whose body
  legitimately depends on per-call request state that no `scope_key` can
  capture. Mutually exclusive with `scope_key`.
- `scope_key=callable` — appended to the cache key. Returns a short string
  summarising whatever request-scoped state the body depends on (e.g. the
  hash of the allowed-KB-ids contextvar). Lets the block stay cached across
  calls that share the same scope without crossing scopes.

See `framework/prompts/block_registry.py` for the full caching contract.

## Validation guarantees

These checks run at server startup, before any tenant work begins:

- **Unknown agent name** — if any block declares `agents=["TypoAgentt"]` and
  `TypoAgentt` is not a registered agent implementation, startup fails with
  a `difflib` "did you mean" suggestion.
- **Name collision** — two blocks registering under the same name from
  different source files raise. Re-imports of the same file are idempotent.
- **Single-string `agents=`** — both `@prompt_block` and `static_block` reject
  single-string targets. Use `agents=["MainAgent"]`, not
  `agents="MainAgent"`. YAML frontmatter likewise requires a list:
  `agents: [MainAgent]` or `agents:\n  - MainAgent`.
- **Unsupported agent aliases** — `root_agent`, `all_sub_agents`, and `all_agents`
  are rejected. Omit `agents` for all agents or list exact agent names.
- **Empty `agents=[]`** — prompt blocks reject empty lists. Omit `agents` for
  all-agent targeting, or list the exact agent names that should receive the block.


Dynamic blocks can set `snapshot="conversation_start"` on `@prompt_block`. Chat retains the first nonempty
rendering for the conversation in server-owned metadata. Subsequent turns reuse that rendering before calling
the builder or its external service. Assignment and placement rules still apply.

## Instruction ownership

Assigned skill, knowledge-base and artifact catalogs own their resource guidance. Tool descriptions own tool-specific
calling instructions. Universal static blocks describe shared output, citation and execution behavior; references to
optional retrieval helpers explicitly depend on their presence in the active catalog. Core prompt text avoids naming
customer-only business tools. Extension-owned artifact specs teach their own UI vocabulary and examples.

Prompt provenance and explicit invocation preview make composition differences inspectable. Render-equivalence
checks protect intentional wording moves; a token-count reduction or a passing scripted transport fixture alone
does not establish better model behavior. Retain general instructions until representative provider/corpus
comparisons support further removal.
