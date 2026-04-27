# Code Quality & AI Smells Review

**Review date:** 2026-04-25
**Scope:** Current tree, representative production files across `framework/agents`, `framework/llm`, `framework/database`, `app/endpoints`, `tools`, `framework/knowledge`, and prompts/artifacts/skills discovery.
**Constraints followed:** No product-code edits. No large test suites run. Top-level `REVIEW.md` and `CHANGELOG-REVIEW.md` were requested for deletion but are not present in this checkout.

## Holistic Assessment

AgentFlow's core shape is valid for the product: a FastAPI backend, import-time content discovery, database-per-tenant persistence, tool-using agents, and a RAG layer all clearly belong. The quality risk is not that these systems should disappear wholesale; it is that several boundaries have blurred into "do everything here" modules and compatibility paths that conflict with the repo's pre-launch rule: no speculative abstractions, no dead compatibility, no silent degradation.

The biggest deletion opportunities are structural:

- Delete or consolidate the duplicate conversation API surface in `app/endpoints/conversations.py`.
- Split `framework/llm/litellm_service.py` by responsibility and remove compatibility-era branches rather than continuing to grow one 2,884-line LLM god service.
- Make content discovery fail loud in production instead of collecting warnings and booting with missing prompts/skills/artifacts.
- Remove pre-launch compatibility fields and aliases in the KB search stack once current callers are migrated.

Localized cleanup is still useful, but most internal nits are symptoms of those larger boundaries. Bias should be: delete stale API surfaces and fallback paths first; only then polish comments and helper shapes.

## Prioritized Findings

### P1. Duplicate Conversation API Surface Should Be Deleted or Merged

**Files:** `app/endpoints/conversations.py:135`, `app/endpoints/conversations.py:704`, `app/asgi.py:264`, `app/asgi.py:275`

`app/endpoints/conversations.py` defines two routers in one file: canonical `router` at `/conversations` and `agent_conversations_router` at `/agent/conversations`. Both are mounted in `app/asgi.py`, and the second router reimplements sidebar/list/full-conversation/title workflows that overlap the canonical router and `ConversationTitleService`.

Examples:

- Canonical list endpoint: `app/endpoints/conversations.py:141`
- Legacy-style agent conversation list: `app/endpoints/conversations.py:760`
- Canonical get metadata/timeline paths: `app/endpoints/conversations.py:206`, `app/endpoints/conversations.py:243`
- Separate full conversation path: `app/endpoints/conversations.py:792`
- Title endpoints living only under the second router: `app/endpoints/conversations.py:710`, `app/endpoints/conversations.py:839`, `app/endpoints/conversations.py:873`

This is a structural smell, not just internal duplication. The route pattern also looks at odds with the current API rule that customer routes live under `/api/v1` with specific `/api/v1/agent/{agent_id}/*` shapes, not a broad `/api/v1/agent/conversations` sidebar API.

**Proposed action:** Choose one conversation API. Prefer keeping `/api/v1/conversations/*` as the canonical surface, move any still-needed title endpoints under it, and delete `agent_conversations_router`. This needs API consumer sign-off because it can break clients.

### P1. `LiteLLMService` Has Become a God Object

**File:** `framework/llm/litellm_service.py:1123`

`LiteLLMService` now combines provider dispatch, chat completions, Responses API adaptation, prompt cache marking, budget enforcement, Redis fallback, DataDog metrics, LLMObs spans, stream normalization, previous response handling, and batch execution. The class starts at `framework/llm/litellm_service.py:1123` and extends through `framework/llm/litellm_service.py:2884`.

Some concrete pressure points:

- Budget helpers live in the same module as provider adaptation: `framework/llm/litellm_service.py:346`, `framework/llm/litellm_service.py:413`, `framework/llm/litellm_service.py:437`
- Chat completions and Responses API both remain first-class paths: `framework/llm/litellm_service.py:1496`, `framework/llm/litellm_service.py:2360`
- The Responses path delegates non-chainable providers back to chat completions: `framework/llm/litellm_service.py:2421`
- Stream adaptation builds chat-compatible chunks from Responses events: `framework/llm/litellm_service.py:2189`, `framework/llm/litellm_service.py:2205`
- Batch calls are tacked onto the same class: `framework/llm/litellm_service.py:2704`

This component should exist, but not in this shape. The current structure invites AI-generated patch accretion: every provider wrinkle becomes another branch, comment block, or helper in the same file.

**Proposed action:** Structural refactor requiring sign-off. Extract budget tracking, observability wrapping, provider/content normalization, and Responses stream adaptation into sibling modules with narrow tests. Decide whether chat completions or Responses is the primary internal contract; delete the other as a public-looking service method if it only exists for transitional compatibility.

### P1. EnhancedLogger Positional Formatting Violates Repo Rules

**Files:** `app/endpoints/conversations.py`, `framework/prompts/discovery.py`, `app/endpoints/execution.py`, `framework/llm/litellm_service.py`

The rules explicitly say `EnhancedLogger` does not support stdlib `%` formatting positional args. Current tree still has violations:

- `app/endpoints/conversations.py:735` uses `logger.exception("Error getting conversation title for %s", conversation_id)`
- `app/endpoints/conversations.py:835` uses `logger.exception("Error getting conversation %s", conversation_id)`
- `app/endpoints/conversations.py:914` uses `logger.exception("Error generating conversation title for %s", conversation_id)`
- `framework/prompts/discovery.py:69`, `framework/prompts/discovery.py:72`, and `framework/prompts/discovery.py:82` use `%s` positional formatting.
- `app/endpoints/execution.py:874` uses `logger.warning("Failed to load sub-agent IDs for eval listing: %s", exc)`
- `framework/llm/litellm_service.py:1960` and `framework/llm/litellm_service.py:2691` use positional args with `%s`.

These are localized fixes, but important because the log text stays literal and the extra values are misinterpreted as structured fields.

**Proposed action:** Convert to f-strings or `event=`/`data=` structured fields. This is a small cleanup PR.

### P1. Persistence Failures Are Treated as Non-Fatal in Agent/Tool Execution

**Files:** `framework/agents/agent.py:1471`, `framework/agents/agent.py:1487`, `framework/agents/tool_executor.py:790`, `framework/agents/tool_executor.py:1256`

Several core execution paths catch broad exceptions from timeline/outbox persistence and continue:

- Pre-tool reasoning enqueue failure records context error but keeps the turn alive: `framework/agents/agent.py:1471`
- Pre-tool text enqueue failure does the same: `framework/agents/agent.py:1487`
- Tool request part persistence failure does not suppress execution: `framework/agents/tool_executor.py:790`
- Tool completion outbox failure does not stall the tool event-queue drain: `framework/agents/tool_executor.py:1256`

This may protect the user stream, but for production readiness it can create "successful" agent interactions with missing durable conversation parts, missing tool lifecycle rows, or incomplete replay/timeline state. That is a structural policy issue: user-visible streaming and durable execution history currently have different failure semantics.

**Proposed action:** Requires sign-off. Decide which writes are critical. For critical conversation/timeline writes, fail the turn or emit an explicit terminal error event. For genuinely best-effort projections, isolate them behind a named best-effort service so the main execution code does not normalize data loss as routine.

### P2. Discovery Subsystems Boot Past Broken Content

**Files:** `framework/prompts/discovery.py:78`, `framework/artifacts/defaults.py:180`, `framework/skills/defaults.py:105`

Import-time content discovery exists for good reasons, but current behavior is permissive:

- Prompt discovery catches any exception per folder, stores `result.errors`, logs, and continues: `framework/prompts/discovery.py:78`
- Artifact discovery skips invalid artifact modules unless `strict=True`: `framework/artifacts/defaults.py:180`
- Skill discovery skips invalid `SKILL.md` content and continues: `framework/skills/defaults.py:105`

In development this is ergonomic. In production bootstrap, it can ship an agent with missing instructions, missing artifact defaults, or missing skill playbooks. That is exactly the kind of silent degradation that LLM-generated systems tend to accumulate.

**Proposed action:** Keep tolerant mode for local validation tools, but make production startup/tenant bootstrap strict by default. Customer extension collisions can remain warnings, but malformed framework content should fail startup.

### P2. KB Search Still Carries Pre-Launch Compatibility Surface

**Files:** `framework/knowledge/search_models.py:62`, `framework/knowledge/search_models.py:90`, `framework/knowledge/search_models.py:193`, `framework/knowledge/vectordb/pgvector_db.py:115`, `framework/knowledge/vectordb/pgvector_db.py:174`, `framework/knowledge/vectordb/pgvector_db.py:1110`

The repo says pre-launch means no backward compatibility code. The KB stack still carries compatibility shims:

- `limit` as deprecated alias for `top_k`: `framework/knowledge/search_models.py:62`
- `filters_sql` as deprecated rejected field: `framework/knowledge/search_models.py:90`
- `SearchRequest = SearchParams` backwards compatibility alias: `framework/knowledge/search_models.py:193`
- PGVector final guard for legacy raw SQL filters: `framework/knowledge/vectordb/pgvector_db.py:115`
- Legacy nested `custom` metadata flattening: `framework/knowledge/vectordb/pgvector_db.py:174`
- `_keyword_search` still accepts `filters_sql`: `framework/knowledge/vectordb/pgvector_db.py:1110`

Some guards may be security-relevant while external callers are still untrusted, but the alias/deprecated fields are product-contract bloat.

**Proposed action:** Migrate all current callers to `top_k` and `metadata_filters`, then delete `limit`, `filters_sql`, `SearchRequest`, and the PGVector compatibility parameters. Keep security rejection only at API boundaries if needed.

### P2. Endpoint Layers Repeat Broad `except Exception -> HTTP 500`

**Files:** `app/endpoints/conversations.py:201`, `app/endpoints/llm.py:239`, `app/endpoints/llm.py:425`, `app/endpoints/llm.py:545`, `app/endpoints/approval.py:145`, `app/endpoints/settings.py:65`

Many endpoint functions wrap their whole body in `try/except HTTPException/except Exception`, log, then raise a generic 500. This pattern appears throughout `conversations.py`, `llm.py`, `approval.py`, `settings.py`, `management.py`, and KB endpoints.

The smell is not "never catch at endpoints"; it is that the catch blocks are repetitive, hide typed domain errors, and add little beyond what FastAPI/global exception handlers should do. The repetition also encourages new endpoints to copy a blanket handler rather than model expected failure modes.

**Proposed action:** Localized cleanup by domain. Let unexpected exceptions bubble to the global handler. Catch only expected domain exceptions where the endpoint can map them to a specific status code.

### P2. LLM and Agent Files Contain Long Historical Comments That Should Become Design Docs or Be Deleted

**Files:** `framework/llm/litellm_service.py:107`, `framework/llm/litellm_service.py:181`, `framework/llm/litellm_service.py:1184`, `framework/llm/litellm_service.py:2401`, `framework/agents/agent.py:788`, `framework/agents/agent.py:1443`

There are several high-effort comments that explain incidents, old behavior, or nuanced rescue paths inline. Some are valuable, but their density makes hot-path code harder to audit:

- Fire-and-forget metrics scheduling rationale: `framework/llm/litellm_service.py:107`
- Anthropic cache metric manifesto: `framework/llm/litellm_service.py:181`
- LiteLLM request cache policy: `framework/llm/litellm_service.py:1184`
- Responses API provider-routing explanation: `framework/llm/litellm_service.py:2401`
- Artifact middleware rescue outcomes: `framework/agents/agent.py:788`
- Outbox history explanation in turn loop: `framework/agents/agent.py:1443`

These read like review notes preserved in code. That is a common AI-smell: comments accumulate to justify complex code instead of the code being split into named units.

**Proposed action:** Do not blindly delete all of them. Move enduring design rationale into module docs or ADR-style docs, then replace inline blocks with named helpers and short comments. This is best done after the structural refactors above.

### P3. Redundant Defensive Normalization in API Helpers

**Files:** `app/endpoints/conversations.py:88`, `app/endpoints/conversations.py:96`, `app/endpoints/llm.py:113`, `app/endpoints/llm.py:134`, `app/endpoints/llm.py:514`

Several helpers defensively accept dict-like and object-like shapes in places where the endpoint controls the upstream service:

- `_to_iso` accepts any object with `isoformat` and otherwise stringifies: `app/endpoints/conversations.py:88`
- `_scheduled_wakeup_to_response` casts every dict field via `str()`/`int()`: `app/endpoints/conversations.py:96`
- LLM chunk extraction supports both dict and object chunks: `app/endpoints/llm.py:113`
- Finish-reason extraction repeats the same dict/object pattern: `app/endpoints/llm.py:134`
- Autocomplete content extraction repeats result-shape probing: `app/endpoints/llm.py:514`

Some boundary normalization is useful. The smell is that these conversions are scattered at endpoint level instead of at the service adapter boundary. It makes impossible shapes look expected.

**Proposed action:** Normalize LiteLLM responses once in `framework/llm`, and return typed response objects from scheduling/store services. Then delete endpoint-level shape probing.

## Deletion Plan

1. **Delete duplicate conversation routes** after confirming consumers. Move necessary title operations under the canonical `/conversations` router first.
2. **Delete KB compatibility fields/aliases** after migrating current callers: `limit`, `filters_sql`, `SearchRequest`, PGVector compatibility parameters.
3. **Delete permissive production discovery** by making framework prompt/artifact/skill discovery strict during startup.
4. **Delete endpoint blanket exception wrappers** where no domain mapping happens.
5. **Delete or move historical inline comments** once the underlying code has named helpers/modules.

## Localized Cleanup Queue

- Fix EnhancedLogger positional formatting violations listed above.
- Replace endpoint dict/object probing with typed adapter results.
- Revisit persistence failure semantics in agent/tool execution before launch.
- Review `framework/llm/litellm_service.py` for extraction targets before adding any new provider behavior.

## Verification

No tests were run, per instruction not to run huge suites. Review was based on direct source inspection and targeted `rg` searches against the current worktree.
