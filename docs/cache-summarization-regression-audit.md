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

The repository snapshot contains 955 Python files under `tests/`, 11,043 Python test functions, and 349,700 lines of Python test code. Those counts are not evidence of protection. Before this change, 154 focused tests across the affected modules passed while the production contracts below were still broken.

The final local blocking gate selected 12,604 cases and passed all 12,604, with 360 deselected and two third-party dependency warnings. The first-party unawaited-`AsyncMock`, Redis client destructor, duplicate OpenAPI operation ID, and deprecated Alembic configuration warnings found during the audit were fixed. The repository type-check command exits successfully with zero errors and 745 warnings. A green result therefore still does not mean “type-clean”; error, warning, and teardown states must be reported separately.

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
