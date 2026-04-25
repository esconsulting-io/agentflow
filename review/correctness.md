# Correctness & Bugs Deep Dive

**Date:** 2026-04-25
**Scope:** Current-tree review focused on off-by-ones, races, missing awaits, context leakage, broken error propagation, incorrect state transitions, silent failures, resource leaks, cancellation bugs, and dangerous broad exception handlers.
**Constraints:** Review-only. No product-code changes. No large test suites run.

## Holistic Read

The current tree has moved several previously risky areas toward the right primitives:

- Tenant-scoped lifespan workers now use `tenant_context(...)` in the batch/cache/scheduled-job paths (`app/lifespan.py:224`, `app/lifespan.py:252`, `app/lifespan.py:289`, `app/lifespan.py:339`), which is the right boundary for per-tenant polling tasks.
- SSE slot release now has an exactly-once release guard and early release on cancellation/generator exit (`framework/utils/sse.py:307`, `framework/utils/sse.py:312`, `framework/utils/sse.py:405`, `framework/utils/sse.py:419`, `framework/utils/sse.py:443`).
- The persistence outbox is the right structural primitive for hot-path streaming writes. The remaining issue is not the primitive; it is the contract at the enqueue boundary when the durable write itself fails.
- Conversation timeline construction is mostly treating persisted data as the source of truth and has graceful handling for missing assistant metrics (`framework/services/timeline_service.py:646`).

Bias toward deletion: the places most worth simplifying are duplicate/legacy endpoint surfaces and bespoke ownership checks. Prefer routing user-facing paths through one access-control helper instead of adding local checks at each endpoint.

## Prioritized Findings

### P1 - Universal attachment upload checks conversation existence, not caller ownership

**Refs:** `app/endpoints/attachments.py:506`, `app/endpoints/attachments.py:511`; access helper contract at `framework/database/postgresql.py:2439`.

`upload_universal_attachment` verifies an optional `conversation_id` with `db.verify_conversation_access(conversation_id)` and omits `current_user.auth0_user_id`. Per the DB helper docstring, omitting `user_id` intentionally becomes an existence-only internal/system check (`framework/database/postgresql.py:2447`). This means any authenticated user in the same tenant who knows a conversation id can upload an attachment linked to another user's conversation.

The bug is a boundary problem: endpoint code is calling the lower-level DB helper in its internal mode. User-facing routes should not decide whether ownership applies by remembering to pass a nullable parameter.

**Action:** Localized cleanup. Use `require_conversation_access(conversation_id, current_user.auth0_user_id)` or pass the user id explicitly before accepting the upload. Prefer deleting the direct `get_database()/verify_conversation_access()` branch from the endpoint and using the shared access-control service.

### P1 - Scheduled job idempotency is keyed to wall-clock minute, not the claimed scheduled run

**Refs:** due-job select at `framework/workers/scheduled_job_worker.py:38`; execution key at `framework/workers/scheduled_job_worker.py:145`; next-run advance before handler at `framework/workers/scheduled_job_worker.py:151`.

`_get_due_jobs` reads active due jobs without claiming or locking the job row, and `poll_tenant` deduplicates executions with `execution_key = f"{job_id}:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M')}"`. Two replicas polling the same overdue job in the same minute are mostly deduped by the unique execution key, but the key is based on processing time, not the scheduled fire time. If a due job remains visible across a minute boundary before one worker advances `next_run_at`, a second execution can be admitted for the same scheduled occurrence.

The current "advance before handler" choice prevents long handlers from being picked up repeatedly, but it also means a failed handler records failure and advances the schedule rather than retrying the missed run. That may be acceptable for cron-like "best effort" jobs, but it should be an explicit state-machine decision rather than an artifact of when `next_run_at` is updated.

**Action:** Structural sign-off required. Replace minute-based idempotency with a durable claim keyed by `(job_id, scheduled_run_at)` or a row-level `UPDATE ... WHERE next_run_at <= now() RETURNING ...` claim. Then decide explicitly whether handler failure should retry the same scheduled occurrence or advance to the next one.

### P2 - Outbox enqueue failures are swallowed after the code has promised durability

**Refs:** pre-tool text/reasoning enqueue catches at `framework/agents/agent.py:1458` and `framework/agents/agent.py:1475`; tool completion enqueue catch at `framework/agents/tool_executor.py:1245` and `framework/agents/tool_executor.py:1256`.

The outbox contract says once `enqueue_outbox(...)` returns, the write intent is durable. That is good. But when enqueue itself fails, the agent/tool paths catch broad `Exception`, record only an in-context error, and keep the turn moving. The user can see streamed text or tool completion in-memory while the durable conversation row was never inserted. For tool completion, the comment explicitly accepts that the persistence is "lost for this tool" (`framework/agents/tool_executor.py:1267`).

This is a structural boundary issue, not a missing await. Either persistence is required for the turn contract, or the stream needs a first-class degraded-persistence state that callers/UI/operators can observe. Today it is neither: the turn may succeed from the client perspective while reload/history reconstruction silently diverges.

**Action:** Structural sign-off required. Decide the product contract for "DB unavailable during streaming." If durable history is required, fail the turn or emit a terminal error when enqueue fails. If availability wins, persist an explicit degraded marker/metric outside the conversation row and surface it in SSE so the mismatch is not silent.

### P2 - Streaming LLM failures lose their original exception type

**Refs:** `framework/llm/litellm_service.py:1308`, `framework/llm/litellm_service.py:1310`.

`_track_streaming_metrics` correctly lets `OperationCancelled` propagate, but every other stream exception is wrapped as `RuntimeError`. Endpoint streaming code has typed handlers for provider/network failures (`app/endpoints/llm.py:309`), but after wrapping those callers only see a generic runtime failure. This reduces retry/telemetry accuracy and makes semantic errors indistinguishable from implementation failures.

**Action:** Localized cleanup. Preserve known operational exception types (`TimeoutError`, LiteLLM/OpenAI provider errors, response-state errors) and only wrap unknown exceptions. Keep `OperationCancelled` as-is.

### P3 - EnhancedLogger positional formatting masks failures in exception paths

**Refs:** `framework/database/postgresql.py:2463`; `app/endpoints/conversations.py:735`, `app/endpoints/conversations.py:835`, `app/endpoints/conversations.py:914`; `framework/prompts/discovery.py:69`, `framework/prompts/discovery.py:72`, `framework/prompts/discovery.py:82`; `app/endpoints/execution.py:874`.

The project rule is correct: `get_logger()` returns `EnhancedLogger`, whose positional arguments are `event`, `data`, `agent`, etc., not stdlib `%` format args. These calls leave `%s` placeholders in the message and misclassify the dynamic values as structured fields. In `framework/database/postgresql.py:2463`, for example, a DB access-control failure would log the literal template instead of the conversation/user/error values.

This is mostly observability correctness, but it matters during production incidents because the error propagation path already converts many failures to generic HTTP 500s.

**Action:** Localized cleanup. Convert to f-strings or pass `event=` / `data=` intentionally. Add a narrow lint/script check for `logger.*("%s", ...)` against `EnhancedLogger` call sites and delete existing stragglers.

## Sign-Offs / No Current Finding

- **Lifespan tenant context leakage:** signed off for the reviewed paths. Batch/cache/scheduled-job workers now scope tenant state with `tenant_context(...)`; outbox worker sets/resets tenant in `framework/workers/outbox_worker.py:35`.
- **SSE slot release leaks:** signed off. Release is guarded by `_slot_released` and called on cancel, generator exit, and finally.
- **Missing awaits/unawaited coroutines:** no concrete hot-path missed await found in this pass.
- **Conversation timeline missing metrics:** signed off. Missing assistant metrics log and degrade to `{}` rather than 500ing the timeline.
- **Memory block multi-write CAS:** signed off. `cas_update_memory_blocks_atomic` uses one transaction and returns `None` before commit if any block CAS check fails (`framework/database/postgresql.py:2659`).

## Suggested Next Review Slices

1. Delete or consolidate duplicate conversation title/list/read endpoints under the canonical conversation router so access and response semantics live in one place.
2. Add focused tests for attachment ownership, scheduled-job duplicate prevention across minute boundaries, and outbox enqueue failure behavior.
3. Add a small static check for EnhancedLogger positional formatting before release.
