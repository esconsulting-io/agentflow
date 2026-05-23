# E2E Flow Refactor Audit

Date: 2026-05-21

This audit traces user-facing workflows through the AgentFlow runtime and captures the concrete simplifications, fixes, and remaining refactor candidates found while walking the code path. Line numbers refer to the repository state from this audit.

## User Goals

AgentFlow users are generally trying to do one of five things:

1. Ask an agent a rich question with attached files, mentions, selected knowledge bases, memory, prompt blocks, and streaming output.
2. Invoke a specialized sub-agent directly from a product surface while expecting the same context contract as normal chat.
3. Run a specific tool directly and get deterministic persistence, streaming, cancellation, and idempotency.
4. Preview the exact prompt/runtime context before a live run, especially when files or prompt blocks are involved.
5. Reach a tenant that is ready to serve the correct code-managed agents, tools, knowledge bases, skills, artifacts, and prompt defaults.

The main risk pattern is not "missing a feature" in isolation. It is parity drift: a secondary endpoint accepts the same request model but quietly skips part of the main chat enrichment pipeline, causing the LLM to answer from less context than the user selected.

## Flow 1: Main Agent Chat

Example: a user asks MainAgent, "Summarize Acme's open risk," with an uploaded brief, an `@account` mention, a selected Sales KB, memory auto-recall, custom prompt blocks, and streaming enabled.

Trace:

1. FastAPI mounts the execution router under `/api/v1` in `app/asgi.py:455-513`.
2. `POST /api/v1/agent/{id}/chat` enters `chat_with_agent()` in `app/endpoints/execution.py:1757`.
3. The endpoint checks user or machine-scope auth before doing work at `execution.py:1780-1784`.
4. Duplicate continuation requests are rejected before expensive work via request locks at `execution.py:1785-1814`.
5. Streaming capacity is reserved up front at `execution.py:1815-1821`.
6. User settings and the agent are loaded by `_init_authenticated_request()` at `execution.py:1823-1827`, then model/user defaults and personalization contextvars are applied before the parallel gather.
7. Requested KBs are narrowed through the per-agent access gate at `execution.py:1852-1858`.
8. The conversation row is resolved or created at `execution.py:1878-1893`.
9. History is rebuilt from canonical conversation parts, including regenerate cascade and memory checkpoint invalidation, at `execution.py:1895-2056`.
10. Context references, KB search, attachments, archival memory, conversation memory, user profile, and prompt blocks are gathered concurrently at `execution.py:2058-2164`.
11. Empty requested attachments fail closed at `execution.py:2175-2176`.
12. Shared helpers resolve context refs, search KBs, and pack KB results, entity mentions, and file text into context tags at `execution.py:461-532`.
13. Image attachments auto-select a vision model inside `_prepare_enriched_llm_input()` at `execution.py:517-519`.
14. Memory recall is injected into reminder blocks and enrichment metadata at `execution.py:2196-2202`.
15. Final LLM input is built as plain text or vision content parts at `execution.py:2206-2212`.
16. Runtime kwargs and request context are assembled at `execution.py:2214-2258`.
17. The persisted replay artifact stores the exact LLM-facing turn input at `execution.py:2252-2258`.
18. The raw user message is persisted separately from enrichment metadata at `execution.py:2263-2270`.
19. `Agent.run()` receives the preloaded history, seq map, request context, and runtime overrides at `execution.py:2286-2306`.
20. `Executable.run()` creates `ExecutionContext`, registers cancellation, emits lifecycle events, and applies observability at `framework/models/executable.py:542-659`.
21. `Agent._do()` delegates preparation to `_prepare_run()` at `framework/agents/agent.py:1641-1730`.
22. `_prepare_run()` skips DB history rebuild when `history_preloaded=True`, validates seq-map length, appends the current user message once, and runs memory pruning plus Responses-chain load at `framework/agents/agent.py:1811-1904`.

Assessment:

- This path is heavy, but internally coherent: auth, dedup, context selection, enrichment, persistence, and run execution are in a logical order.
- The endpoint already avoids duplicate history rebuild by passing `history_preloaded=True` to `Agent.run()`.
- The second pass extracted shared context-ref, KB-search, and enriched-input helpers so chat and direct sub-agent run now share the most drift-prone enrichment behavior.

## Flow 2: Direct Sub-Agent Run

Example: a user opens a specialized agent surface and asks RecordsAgent, "Summarize this account," with the same attachment, mention, and KB selections as a normal chat.

Pre-fix behavior:

- The request model was `SubAgentCallRequest`, which inherits the rich base chat fields, but the endpoint only forwarded `request.message` and skipped attachment content, context refs, KB search, and packed turn replay.
- It persisted the current user message before calling `execute_as_tool(conversation_history=[])`. Because the call is root-like (`parent_call_id=None`), `Agent._prepare_run()` could rebuild from DB and append the current message again, creating duplicate-current-turn risk.

Trace after fix:

1. `POST /api/v1/agent/{id}/subagents/{subagent_id}/run` enters `run_sub_agent_directly()` at `execution.py:2925`.
2. The parent agent and requested sub-agent are loaded at `execution.py:2944-2959`.
3. Regenerate markers are rejected because only the main chat endpoint implements regenerate replay semantics at `execution.py:2951-2955`.
4. Continuation request locks are acquired before expensive enrichment work at `execution.py:2961-2984`.
5. Direct sub-agent conversations are explicitly owned by the sub-agent DB id, and existing conversations are checked for matching ownership at `execution.py:2997-3020`.
6. User defaults, memory policy, selected KBs, selected skills, and selected artifacts are applied before context gathering at `execution.py:3022-3039`.
7. Prior history is rebuilt before the new user part is persisted at `execution.py:3041-3059`.
8. Context refs, KB search, attachments, memory recall, user profile, and prompt blocks are gathered in parallel at `execution.py:3061-3168`.
9. Empty requested attachments fail closed at `execution.py:3170-3171`.
10. KB results, entity refs, attached documents, and image model selection use the same helper as chat at `execution.py:3173-3178`.
11. Memory reminders, request context, and enrichment metadata are merged at `execution.py:3180-3209`.
12. Vision/text content parts are built through the shared attachment helper at `execution.py:3211-3217`.
13. The replay artifact now stores the enriched `sub_agent_input` at `execution.py:3252-3258`.
14. The raw user message remains the display/persistence content, while enrichment metadata and attachment links are persisted at `execution.py:3260-3268`.
15. `execute_as_tool()` now receives the preloaded history, seq map, and `history_preloaded=True` at `execution.py:3283-3297`.
16. `SubAgent.execute_as_tool()` accepts non-string content parts and forwards history controls plus runtime overrides as runtime flags instead of leaking them into prompt payload kwargs at `framework/agents/sub_agent.py:270-390`.

Outcome:

- Direct sub-agent calls now have context parity with main chat for attachments, mentions, selected KBs, memory reminders, prompt blocks, and image model selection.
- Existing conversation runs avoid the duplicate-current-user-message path because history is loaded before persistence and passed as preloaded history.
- Runtime controls such as `max_turns`, `selected_tools`, planning/reflection flags, and `reasoning_summary` now bind to `Agent._do()` instead of being serialized into the sub-agent prompt payload.
- Multipart vision inputs are now preserved explicitly in `SubAgent._extract_message_from_tool_input()` at `framework/agents/sub_agent.py:247-268`, instead of relying on incidental `safe_json_loads()` behavior for non-string values.
- Tests now pin rich context parity, regenerate rejection, agent-owned conversation checks, and image attachment model promotion in `tests/api/test_tool_and_subagent_endpoints.py`.

## Flow 3: Direct Tool Run

Example: a user clicks "run weather lookup" or retries a tool action with an idempotency key.

Trace:

1. `POST /api/v1/agent/{id}/tools/{tool_id}/run` enters `run_tool_directly()` at `execution.py:2613`.
2. Tool context and bearer token are set before agent lookup at `execution.py:2635-2644`.
3. The tool is resolved first on the parent agent, then on sub-agents at `execution.py:2646-2677`.
4. Ownership context is reset to the actual tool owner to avoid parent-agent attribution leakage at `execution.py:2681-2688`.
5. Idempotency locks are acquired before conversation creation at `execution.py:2690-2723`.
6. Conversation creation uses stable source IDs for idempotent retries at `execution.py:2733-2761`.
7. A single sequence slot is reserved and a tool request part is started at `execution.py:2773-2787`.
8. Tool execution is wrapped by `_direct_tool_persisting_stream()` at `execution.py:2800-2805`.
9. Streaming is detached through the relay/watchdog path at `execution.py:2807-2850`; non-streaming collects and finalizes synchronously at `execution.py:2852-2870`.
10. Locks, SSE slots, and conversation-run status are cleaned up on cancellation, HTTP errors, and unexpected exceptions at `execution.py:2871-2922`.

Assessment:

- This path is more self-contained than chat and sub-agent run, and its idempotency boundary is in the right place.
- The code comments are doing real work here, but the function is long. A future cleanup could extract "resolve tool owner", "idempotent conversation creation", and "finish run on exception" helpers.

## Flow 4: Full Prompt Preview

Example: a tenant admin previews the exact prompt for MainAgent with a selected KB, a prompt block, and an image attachment while a text-only model is selected in the UI.

Pre-fix behavior:

- Full prompt preview built multipart content with `build_user_content()`, but only selected the default vision model when no model was provided. If the UI sent a supported text-only model, image parts were dropped from preview while live execution used the vision-model fallback.
- Pyright also reported existing warnings from heterogeneous `asyncio.gather()` inference and nullable prompt-block categories, making future endpoint edits harder to review cleanly.

Trace after fix:

1. `POST /api/v1/agent/{id}/prompts/full-preview` enters the full-preview route at `app/endpoints/prompts.py:340`.
2. Attachments, context refs, KB search, memory recall, prompt blocks, and user profile are gathered concurrently at `prompts.py:417-461`.
3. Image detection now uses the canonical vision formatter helper and promotes both missing models and text-only models to the default vision model at `prompts.py:479-481`.
4. Preview content is built through the same `build_user_content()` helper used by execution routes at `prompts.py:514-520`.
5. Prompt-block category lists are now typed as sorted strings rather than sorted nullable values at `prompts.py:269` and `prompts.py:645`.

Outcome:

- Prompt preview no longer gives a false text-only representation when an image attachment and text-only model are supplied.
- Image file-type checks now normalize case in `framework/execution/attachments.py:83-90` and share the same normalized detector in `framework/vision/message_formatter.py:23-31`, so `.PNG`/`.JPG` metadata follows the same path as lowercase extensions.
- The endpoint now type-checks with zero pyright warnings, reducing noise around future prompt-preview edits.
- `test_full_prompt_preview_image_attachment_overrides_text_only_model` pins the image/model behavior in `tests/api/test_prompts_api.py`.

## Flow 5: Lazy Tenant Registry Bootstrap

Example: the first request for a tenant arrives after deploy. The tenant needs code-managed agents, relationships, tools, KBs, skills, artifacts, and prompt defaults converged before the agent registry is treated as ready.

Trace:

1. Startup discovers/mounts routers in `app/asgi.py:455-513`; tenant discovery for background worker startup is in `app/lifespan.py:252-282`.
2. Lazy first-request registry init enters `DatabaseBackedRegistry._ensure_tenant_initialized()` at `framework/agents/database_registry.py:83-130`.
3. `bootstrap_tenant()` converges code-managed system data at `framework/bootstrap/tenant_bootstrap.py:485-570`.
4. Agent, relationship, tool, KB, and resource-catalog failures append fatal `result.errors` at `tenant_bootstrap.py:488-544`.
5. Bootstrap raises `TenantBootstrapError` if fatal errors exist at `tenant_bootstrap.py:567-568`.
6. The registry now propagates both fatal and unexpected bootstrap exceptions at `database_registry.py:107-118` instead of warning and continuing into `db.list_agents()`.
7. Name-to-id cache construction now skips invalid rows through `_cache_agent_name()` at `database_registry.py:75-81`, and `refresh_name_cache()` reuses the same validation at `database_registry.py:330-335`.

Outcome:

- First request now fails loudly if tenant bootstrap only partially converged.
- The registry no longer seeds an apparently valid name-to-id cache after fatal bootstrap failure.
- The tests `test_tenant_bootstrap_error_propagates` and `test_tenant_bootstrap_unexpected_error_propagates` pin this behavior in `tests/unit/framework/test_tenant_separation.py`.

## Refactor Candidates

1. Continue extracting toward a shared `prepare_agent_turn()` helper from `chat_with_agent()` and `run_sub_agent_directly()` for: history rebuild, attachments, memory recall, prompt blocks, replay artifact creation, and raw-message persistence. Context refs, KB search, and input packing are already consolidated.
2. Split `app/endpoints/execution.py` by execution surface: chat, direct tool, direct sub-agent, SSE relay/recovery, and shared turn-prep helpers. The current file is useful but too large for future parity work.
3. Promote the "rich request fields require rich enrichment" invariant into a contract test that runs against every endpoint accepting `BaseAgentRequest` descendants.
4. Extract direct tool owner resolution and idempotency handling into helpers. The behavior is sound, but the route is long enough that cleanup risk is higher than necessary.
5. Consider namespacing direct sub-agent source-id deduplication by sub-agent id. The new ownership check prevents cross-agent continuation, but a reused source/source_id tuple for two different sub-agents will now fail closed rather than opening a sibling conversation.
