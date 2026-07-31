# Cache, Summarization, and Conversation Continuity Audit

Date: 2026-07-28

## Scope

This audit traced these production flows:

1. A tool succeeds, its large result is summarized, and the full result is cached.
2. A later turn retrieves a cache, artifact, or persisted tool response with `get_cached_result`.
3. Conversation compaction replaces old model-window messages with a summary while the original parts remain persisted.
4. A parent delegates work, the child reports progress, and the parent is woken.
5. Dynamic prompt blocks cache successful content without turning transient partial failures into durable prompt state.
6. Expired cached results are deleted by the background lifecycle worker.
7. Required prompt configuration resolves from authoritative PostgreSQL, and ambiguous distributed request locking fails closed.

The repository snapshot contains 955 Python files under `tests/`, 11,043 Python test functions, and 349,700 lines of Python test code. Those counts are not evidence of protection. Before this change, 154 focused tests across the affected modules passed while the production contracts below were still broken.

The final local blocking gate selected 12,604 cases and passed all 12,604, with 360 deselected and two third-party dependency warnings. The first-party unawaited-`AsyncMock`, Redis client destructor, duplicate OpenAPI operation ID, and deprecated Alembic configuration warnings found during the audit were fixed. The repository type-check command exits successfully with zero errors and 746 warnings. A green result therefore still does not mean “type-clean”; error, warning, and teardown states must be reported separately.

The final focused prompt-configuration and request-coordination gate selected 374 cases: 373 passed and the real PostgreSQL query test skipped because the local `DATABASE_URL` was absent. The skip is selected, not silently deselected, and runs when the database fixture is available.

## Runtime Contracts

| Contract | Required behavior | Failure found | Resolution |
|---|---|---|---|
| Successful tool result | Cache summarization is an optimization and cannot change tool success into failure. | A missing or failing summarizer escaped through the tool executor after the tool had succeeded. | Missing summarizers now skip caching, and the executor preserves the full successful result if any cache step fails. |
| Cache reference schema | Prompt guidance must describe fields the runtime actually returns. | Guidance advertised a nonexistent `preview` field. | Guidance now names `summary`, `cache_id`, `tool_name`, `cached_at`, and `expires_at`. |
| Cached-result hydration | A successful hydration must deliver the complete resolved payload to model history. | Oversized `cr_`, `art_`, and persisted `call_` payloads could return a truncated success wrapper that encouraged another ineffective hydration. | The real history serializer budget now gates hydration. Oversized payloads raise non-retryable `CachedResultTooLarge`, preserve the stored source, and provide source-class recovery without a same-ID retry loop. |
| Task cache policy | Fewer than 10 returned tasks stay raw; 10 or more use the cache handoff. | `list_tasks` always cached even one small task, adding latency and persistence for no history benefit. | `list_tasks` now has an explicit 10-item boundary independent of row byte size. Nine large rows remain raw; ten compact rows produce the registered summary and canonical cache reference. |
| Compaction failure | Dropped history must be visible and recoverable. | A whitespace-only summary silently removed old turns. | The model window now receives an explicit history-gap notice directing it to current-conversation retrieval. |
| Current-chat recall | Original persisted turns must remain searchable after compaction. | Only past-conversation recall existed; it intentionally excluded the current conversation. | `search_current_conversation` searches the exact active conversation, including persisted tool and sub-agent payloads. It reconstructs several separated matching anchors under one output budget rather than discarding all but the best match. Root agents can recall the whole chat; sub-agents are restricted to their execution scope. Bounded reconstruction filters hidden/injected rows. |
| Child-to-parent delivery | A committed child message must retain a recoverable wake intent across process death. | Transcript persistence was durable, but the parent wake was only a process-local task. | The child transcript row and wake outbox row commit together. Outbox application creates a deterministic durable wake job in the claim transaction, then dispatches it only after commit for low latency; the batch worker remains the crash fallback. Failed parent runs are requeued with a bounded retry budget and never recorded as successful. Delayed wake prompts do not claim the child remains blocked; terminal children receive notification-only handling. |
| Cached-result not-ready state | A retrieval either returns content or fails through the tool error channel. | In-flight calls raised `ToolError`, while other unavailable call results returned success-shaped error dictionaries. | Every unavailable `call_` result now raises retryable `ToolError` with `error_type="ToolResultNotReady"` and only `source` plus `tool_call_id` in its details. |
| Dynamic CRM prompt cache | Partial dependency failure may render usable current content but must not populate the shared cache. | Partial CRM data could be cached for the normal TTL. | Partial content is returned through `SkipPromptBlockCache`, preserving the response while preventing cache population. |
| Expiry cleanup | Cleanup scope must match the owning SQL. | The first audit incorrectly treated the delete as tenant-agnostic. `ResultCache.cleanup_expired()` resolves the current tenant database through `get_database()`. | The per-tenant loop remains. Tenant context is reset between iterations and one tenant failure does not prevent cleanup for the others. |
| Required prompt configuration | Every read must reflect authoritative PostgreSQL state, and a request may execute only after distributed lock ownership is known. | Unbounded Redis work and two sequential prompt-config queries shared one five-second endpoint deadline. Adding a prompt-config cache introduced both per-worker staleness and a cache-aside invalidation race: an old database read could repopulate Redis after a concurrent publish invalidated it. Request-lock timeout fallback could also execute locally after a foreign Redis lock had already rejected `SET NX` but its response stalled. SSE classified the prompt timeout as a generic internal error, could persist an orphan assistant error before the user message existed, and could let the SPA refresh away the local error before persistence caught up. Direct and ordinary stream preflight failures could also leak acquired SSE capacity. | Prompt-config result caching was removed; defaults and the exact user's overrides resolve in one bounded PostgreSQL query on every read. Configured Redis acquisition errors now fail closed as retryable `503` responses instead of falling back locally. An ambiguous acquire compare-deletes its own token, including on caller cancellation; if cleanup cannot be confirmed, `Retry-After` reflects the possible lock TTL. HTTP and SSE expose intentional retryable error contracts; a required-context failure creates no run row or orphan assistant message, while a later preflight failure finalizes any run row it created. Both paths release request, conversation, and SSE leases, and the SPA preserves the terminal local error until a later normal reload can consume the durable row. Prompt mutations require tenant context before any database write and pass that exact tenant to cache invalidation. |

## Test Coverage Assessment

### Production-relevant tests to keep

- PostgreSQL round trips for `cr_`, `art_`, and persisted `call_` retrieval, including cross-conversation isolation.
- PostgreSQL hydration/eviction tests proving that full results remain retrievable after prompt-history eviction.
- Exact current-conversation recall against PostgreSQL with a competing conversation containing the same search phrase and with separated matching turns in one conversation.
- Compaction-to-current-recall round trips, including hidden-neighbor suppression, same-tenant foreign-user isolation, tool-result search, and sub-agent execution scoping.
- The tool-executor boundary test proving a cache failure cannot rewrite a successful tool outcome.
- Blank-summary compaction coverage proving both visible loss disclosure and retrieval guidance.
- CRM partial-failure coverage through the prompt block's cache-control signal.
- PostgreSQL outbox-to-durable-job replay followed by real async-job dispatch and terminal completion, plus unit coverage for post-commit scheduling and failed-run requeue.
- Complete-or-error hydration coverage for fitting and oversized `cr_`, `art_`, and persisted `call_` payloads across character, key, item, and depth limits.
- Tracked model-facing evaluation for a non-task cached child handoff and a task answer whose decisive evidence appears only on page three.
- Prompt-config ownership coverage at the boundary that owns each behavior: `SharedCache` completes multi-page invalidation with per-operation deadlines; request dedup uses local locking only when Redis is unconfigured, fails closed for both definitely failed and ambiguous configured-Redis acquisition, and removes its own token when the caller is cancelled; `PromptConfigService` reads current authoritative state each time, bounds that read, resolves order-independent user overrides, and rejects tenantless mutation before touching the database; registered ASGI chat and direct-sub-agent requests preserve their exact retryable contracts, release acquired request/conversation/SSE leases, and never start a run row when required configuration fails; SSE avoids orphan assistant persistence before the user message exists and terminates bounded finalization after a persisted turn; PostgreSQL selects defaults plus the exact user's overrides once.

The PostgreSQL cache and hydration tests had been marked `slow`, while blocking CI excludes `slow`. The markers were removed. They are now selected by the blocking CI expression; local runs still skip them when `DATABASE_URL` and `TENANT` are absent.

### Tests removed or consolidated in this change

- Removed a duplicated unregistered-summarizer assertion.
- Removed three contrived cache-description wording tests. They exercised string arrangements rather than a user or operator failure.
- Removed the prompt-string test that counted one exact cache-handoff sentence in every agent prompt.
- Replaced the small-task always-cache assertion with exact boundary coverage: nine large rows perform no cache write, while ten compact rows do.
- Consolidated duplicated cached-result retry assertions around the observable `ToolError` contract and added a real PostgreSQL running-request check.
- Added a collision-recovery regression proving child-message wakes use the committed transcript sequence for durable replay and timeout observation.
- Retained the tenant-loop lifecycle tests after tracing `cleanup_expired()` to its tenant-resolved database owner; the proposed global sweep was a false simplification and was removed.
- Replaced CRM's “missing field” assertion with the higher-level requirement: partial useful content is available but is not cacheable.
- Removed an accidental real-Redis dependency from the request/dedup unit-test helper. Those tests reused the literal `conv-lock` key, so an interrupted run left a five-minute serializer lock that made unrelated tests fail or hang. The helper now stubs the serializer; dedicated serializer tests retain the real lock coverage.
- Corrected two conversation-durability integration tests whose setup opened `DATABASE_URL` directly while the production services under test resolved through tenant-scoped `get_database()`. A differing `TENANT` made setup and execution silently use separate databases; both now use the production database owner.
- Removed a KB lifecycle test that asserted mutable `MainAgent` tenant state instead of creating its subject. The controlled PostgreSQL lifecycle test already proves that KB convergence preserves a decorator-owned retrieval assignment and a user override, so the environment-dependent duplicate added failures without additional protection.
- Replaced hardcoded `syncly` tenant values in the LLM-usage outbox integration test with its configured test tenant. The fixture previously selected one database while its payload and spend query selected another.
- Replaced a collection-time “fresh” timestamp in stranded-KB recovery coverage with an age applied at test execution. In a five-minute full suite, the old parameter aged across the production staleness threshold and tested the wrong branch.
- Made the goal-continuation job stub return `None` explicitly. A bare `AsyncMock` returned another awaitable mock, so production code called `.get()` on it and a passing test leaked an unawaited coroutine.
- Stopped ordinary tests from inheriting the process's real Redis URL. Unit and API tests now use deterministic local fallback state; the budget, usage-reconciliation, and request-dedup integration paths opt into real Redis explicitly, use isolated keys, and clean them up.
- Closed shared Redis, shared-cache, and LLM-budget clients on the event loop that used them. This removes the post-pytest “event loop is closed” destructor failure rather than suppressing it.
- Scoped fake `framework.database.connection` modules to the assertions that need them. The prior module monkeypatch survived into the global fixture teardown and made five passing import-guard tests error while resetting context.
- Replaced stable background wake counters and request IDs with isolated or stubbed state where Redis is not the subject. Repeated runs can no longer poison later runs through a five-minute lock or aggregate wake budget.
- Coalesced identical declarative artifact routes at registration and reject conflicting duplicates. Unit coverage asserts the shared discard route mounts once, while the OpenAPI smoke test protects uniqueness across all operation IDs.
- Updated Alembic's deprecated `version_path_separator` setting to `path_separator`, keeping the same OS-path behavior without accepting a warning from every database-backed run.
- Deleted the one-test direct prompt-config exception-handler file. The replacement extends the existing full-preview API regression through the production ASGI exception stack, asserting the entire response contract and that pre-gather work never starts rather than maintaining a second private-mock harness.
- Replaced the 100-line chat/cache/database composition test with separate owner-boundary regressions. The chat test now proves only that it does not add a competing prompt-config deadline; service and cache tests own their respective timeouts.
- Consolidated three Redis-stall tests that asserted cancellation mechanics into one observable local-cache contract for read, write, delete, and prefix invalidation.
- Made user-override coverage independent of database row order and made Redis delete batching coverage follow the production batch constant instead of freezing the value `500`.
- Strengthened detached-stream coverage to consume the relay to natural exhaustion while persistence remains blocked and to assert category, source, message, retryability, and retry-after. This exposed and fixed the generic-internal-error SSE regression that the previous exception-name-only assertion missed.
- Reworked the HTTP regression to inject failure at `_load_prompt_configs` while retaining the real preview implementation and ASGI transport. The prior version mocked the exception pass-through it claimed to protect.
- Bounded detached post-error persistence and run finalization. The regression leaves persistence blocked permanently and proves the detached task still terminates and releases its request lock.
- Removed unreachable non-stream prompt-timeout persistence code. Prompt configuration loads before the user message becomes a persisted conversation turn, so that branch could never receive a conversation ID and only obscured the real cleanup contract.
- Deferred conversation-run creation until required prompt configuration succeeds. A co-stalled run-row insert can no longer delay the stream error or HTTP `503`, and there is no preflight run row to finalize on that path.
- Removed prompt-config result caching entirely. This deletes both worker-local staleness and the cache-aside race where an old database read repopulates Redis after a concurrent publish invalidates it.
- Moved request-lock Redis deadlines to the request-dedup owner. Local locking is used only when Redis is explicitly unconfigured; a configured Redis error or ambiguous timeout returns retryable unavailability instead of risking duplicate execution across workers. The ambiguous path compare-deletes only its generated owner token and advertises the full possible lock TTL if cleanup cannot be confirmed.
- Made sequential lock cleanup cancellation-safe: cancellation while releasing the conversation-turn lock still releases the request-dedup lease.
- Replaced whole-workflow prefix invalidation timing with per-`SCAN` and per-delete deadlines. The regression walks multiple explicit cursor pages, so a healthy invalidation cannot be cut off merely because the complete key set takes longer than one operation budget.
- Kept relay signaling on its concrete no-throw contract and bounded the external failure persistence, run finalization, request-lock release, and watchdog-state cleanup that can actually stall.
- Extended the SPA's existing root-terminal-error flow instead of adding a duplicate prompt-specific harness. It proves any local terminal error blocks the completion refresh that could erase it before AgentFlow persistence completes; the formatter test separately owns the exact prompt-timeout payload and presentation.
- Prevented preflight failures from persisting an assistant-only error row before the corresponding user message exists. The persisted-turn failure regression still proves bounded error persistence after preparation succeeds.
- Replaced tenantless mutation fixtures with explicit tenant scope. Prompt mutation now validates that scope before persistence, so a missing owner cannot commit successfully and then fail during invalidation.
- Updated the PostgreSQL publish/reset service flows to provide and restore their tenant owner explicitly. They now exercise the same pre-mutation contract as production instead of invoking a tenant-scoped service from an impossible tenantless state.
- Repointed the chat knowledge-base authorization fakes at `knowledge_base_scope`, the module that now owns database resolution. Patching a removed import on `execution` tested refactor shape instead of the registered ASGI flow and failed before reaching the authorization assertion.
- Extended registered-ASGI coverage to direct sub-agent stream and non-stream requests and to chat failure on its second distributed lock. Those tests exposed and now prevent request-lock, conversation-lock, and SSE-capacity leaks.
- Bounded the tenant artifact-type cache prime at its owner. A stalled refresh now falls back to code defaults instead of blocking chat or direct-sub-agent execution; programming errors and caller cancellation remain visible.
- Added rolling-shutdown cancellation coverage after stream acceptance but before agent consumption. It proves an already-created run is finalized as cancelled and the conversation lock, request lock, relay, watchdog, and SSE slot all terminate.
- Moved the non-stream user-persistence marker to the `_prepare_agent_chat_run` return boundary. A later programming error now persists a terminal assistant error instead of leaving a lone user turn, while required-context failure still proves no user or assistant row was written.

### Remaining low-value patterns

The affected unit files are disproportionately large and mock-heavy. For example, the tool-executor helper file is over 2,600 lines, the conversation-memory manager file is over 1,700 lines, and the background-sub-agent file is over 2,000 lines. These should not be deleted by percentage or line count. Apply this deletion rule test by test:

Delete or merge a test when its only distinguishing assertion is:

- exact prose, tag count, or formatting with no parser or behavioral consumer;
- a private helper's call shape already covered by a public-flow test;
- a mocked success path that bypasses the persistence, queue, provider, or transaction boundary responsible for the production risk;
- a parameter combination that cannot arrive through the validated runtime boundary;
- an implementation sequence that could change without changing observable behavior.

Keep or add a test when it fails on:

- data loss, cross-conversation access, stale-cache use, incorrect success/failure state, duplicate delivery, missed wake, retry exhaustion, or wrong prompt content reaching the provider;
- a real transaction, queue, provider-request transformation, or persistence boundary;
- a crash/restart or concurrency ordering that has occurred or is credible in production.

Treat warnings from passing tests as failures when they indicate an unawaited coroutine, leaked task/resource, or invalid fixture lifecycle. Dependency deprecations can remain separately tracked, but runtime warnings produced by the test's own control flow invalidate that test as proof.

## Missing Production-Level Tests

Priority order:

1. **Transient CRM recovery.** Fail one CRM dependency, prove partial content is not cached, restore the dependency, and prove the next request builds and caches complete content.
2. **Blocking-CI selection guard.** Fail CI if the named PostgreSQL cache/hydration contract tests are deselected by marker changes. Merely keeping the tests in the repository is not sufficient.
3. **Process-level cache optimization failure.** Run a real tool through execution with a failing summarizer registration and assert the persisted response and streamed terminal state remain successful.
4. **Prompt behavior evals.** Extend model-facing coverage beyond the cached delegation and three-page task scenarios added here to include summarized-history recovery and retrying an unavailable cached result.
5. **Current-recall scale measurement.** Use `EXPLAIN (ANALYZE, BUFFERS)` with a production-shaped long conversation and large tool payloads before adding a generated JSON-payload search vector. Current recall is conversation-scoped, but it computes that vector at query time; an index should be earned against write and storage cost with measured latency.
6. **Redis client cancellation recovery.** Against an isolated real Redis instance, time out one operation and prove the redis-py connection remains reusable. Unit fakes protect AgentFlow's fail-closed contract but cannot establish client-pool behavior.

## Resolved Contract Decision

### Cache handoff

`<cache_handoff>` and `<cache_summary>` were prompt conventions only. No runtime parser verified the tags, the tool name, the cache ID, or their relationship. A child could misspell them or return a stale/mismatched ID and the framework would accept the text.

This differs from an artifact reference. The streaming artifact middleware parses `<artifact ref="art_..." />`, loads the artifact, enforces same-conversation reuse, and replaces the tag with a server-owned marker. It also extracts selected artifact markers from a child result into structured `artifact_ids` for the parent. Nothing performed an equivalent operation for the cache handoff tags; they remained ordinary child-authored text.

The resolved contract removes both XML-shaped tags and supersedes the later bare-ID-only proposal. For one cached retrieval result, the child returns a concise semantic answer followed by `Cache reference: <exact cache_id>`. It does not copy the cache envelope, and it never returns only the ID. This gives the parent enough context to answer immediately while preserving a low-token path to full hydration or UI display.

When an otherwise raw result has no `cache_id`, the child returns it unchanged; caching remains an optimization rather than a correctness dependency. The one bounded exception is a `cache_error` summary returned when the complete value exceeds cache capacity: the child reports that summary and narrower-query recovery without claiming complete rows. When an answer spans multiple pages or tool calls, the child continues until the live pagination contract reports `offset + returned row count >= total` when completeness matters and returns the combined conclusion without attaching one page's reference as though it represented the whole result.

This remains a prompt-level relay rather than machine validation. If exact relay becomes a production requirement, add one server-side typed handoff at the child-result boundary rather than another prompt format.

### Hydration boundary

`get_cached_result` has no generic pagination contract. A successful `cr_`, `art_`, or persisted `call_` retrieval therefore means the complete resolved value fits the same per-result character, key, item, and depth budget used by model-history serialization. Otherwise the tool raises non-retryable `CachedResultTooLarge`; the cache row, artifact, or persisted call result remains intact.

Recovery is source-specific: rerun a narrower source query or use an available cached summary for `cr_`, use the artifact surface for `art_`, and use the durable timeline/result surface for `call_`. An arbitrary `call_` is never replayed unless its source is separately known to be read-only or idempotent. Total assembled-conversation overflow remains the separate visible `HistoryBudgetExceeded` contract.

## Merge Gate

For changes in this subsystem, the merge gate should require:

1. focused unit/component behavior tests;
2. the named PostgreSQL cache, hydration, isolation, and current-conversation tests;
3. lint and type analysis;
4. no unconditional skip or marker-based deselection of production-contract tests;
5. a new regression test that fails before the fix at the highest practical runtime boundary.

Coverage percentage and raw test count are diagnostic signals only. They are not acceptance criteria.
