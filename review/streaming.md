# Streaming & Failure Resilience — Phase 2 Deep Dive

**Status:** Tier-1 critical — this is the highest-stakes axis for the first external deployment.
**Scope:** Every fire-and-forget call, every exception path in the SSE lifecycle, every DB write that can vanish.

*Note: this document was produced under read-only constraints on the sub-agent tool and captures the substantive findings the agent surfaced during its code walk. Expand with code-level fix sketches in Phase 4.*

---

## 1. Fire-and-forget write inventory

Every call routed through `framework.utils.async_tasks.fire_and_forget` that persists data the rest of the system later reads. Each is at risk on OOM/SIGKILL/ALB-timeout — `drain_background_tasks(timeout=10.0)` covers graceful shutdown only.

| # | File:line | What's persisted | Consequence of loss |
|---|---|---|---|
| 1 | `framework/agents/tool_executor.py:1152` | `ExecutionService.complete_execution_part` — terminal state of a tool call | Tool appears "running" forever in the DB while the in-memory view says "done". The next turn's history rebuild either stalls or produces a dangling tool-request row with no response row. **Highest blast radius of any lost write.** |
| 2 | `framework/agents/agent.py:1419` | `_record_reasoning_segment_safe` for pre-tool reasoning | Reasoning text streamed to client but absent from conversation history. Next history rebuild sees a gap; reflection and memory summarisation miss the reasoning. |
| 3 | `framework/agents/agent.py:1434` | `_record_text_segment_safe` for pre-tool text | Same as above for agent-visible text. User read it; DB never saw it. |
| 4 | `framework/agents/tool_executor.py:719, 976` | Other execution-part writes along the tool path (observability-adjacent) | Partial execution metadata missing; not load-bearing for correctness but muddies traces. |
| 5 | `app/endpoints/execution.py:~197` | Dedup-lock release, conversation pre-warming tasks | Lock TTL covers eventually; slight user-visible retry latency during rolling deploy. |
| 6 | `app/endpoints/execution.py:~825` | `_generate_title_background` | Title missing from conversation; minor UX. |
| 7 | `app/endpoints/execution.py:~857` | Attachment link persistence, memory creation schedule | Attachments not linked to turn; memory summarisation skips the turn. |

## 2. Exception paths that close the stream without persisting

Concrete paths where an exception in the SSE pipeline results in data loss or inconsistent state:

1. **LLM stream raises after partial content.** `LiteLLMService.create_response` can raise mid-stream (provider 5xx, `previous_response_id` stale, content filter). The exception propagates through `Agent._process_chat_turn` → `Agent._do` → SSE generator. The generator's `finally` releases the dedup lock and SSE slot but **does not emit a terminal error event to the client** — the stream just closes. The conversation_part row stays `running`.

2. **Tool error event enqueue fails.** `ToolExecutor._run_single_tool` routes errors through `batch.event_queue.put(error_event)`. If the queue is closed or full, the error never reaches the client. The try/finally guarantees the completion-part write (via `fire_and_forget`, see #1 above), but the client sees no notice.

3. **Artifact middleware crash during `flush()`.** Middleware catches `ValueError/TypeError/RuntimeError` and falls back to raw XML streaming. Any partially-assembled artifact buffer is discarded; no persistence attempt, no synthetic close tag.

4. **Conversation memory checkpoint mismatch.** If history rebuild fails because a checkpoint is stale, the code logs and degrades silently — the rebuilt history may be partial. Downstream LLM turn runs with truncated context and has no way to know.

## 3. Cancellation teardown matrix

How `cancel_call(call_id)` propagates across 4 subsystems:

| When cancel fires… | LLM stream | Tool in external HTTP | Sub-agent mid-exec | Artifact middleware |
|---|---|---|---|---|
| **Signal mechanism** | asyncio.Event polled inside stream loop | Same Event; polled only at iteration points | Not registered with root's call_id ❌ | Not polled; flushes on parent stream end |
| **Preemption** | Next chunk boundary (fast) | After the external call returns (potentially slow) | Depends on sub-agent's own loop | N/A — runs synchronously in the chunk handler |
| **State persisted on cancel** | Up to the last awaited persistence write | Depends on where cancel fires | May leave a dangling tool-request row | Partial artifact is discarded |
| **Lock / semaphore release** | `finally` block releases | `finally` block releases | Not guaranteed for nested tasks | N/A |

**Systematic gap:** **Sub-agents are not registered with the root call_id's cancellation token.** Cancelling the root only stops the root's polling; nested sub-agent tasks can continue running, consuming tokens against the tenant budget and emitting tool calls the client will never see. Fix requires threading the token through `register_sub_agent` → `ToolExecutor` → `sub_agent.execute_as_tool` → the sub-agent's own `_do` loop.

## 4. Client-disconnect behaviour

When the HTTP client drops:

1. FastAPI/Starlette detects disconnect → closes the stream generator.
2. `_stream_with_request_lock_release()` `finally` fires — releases dedup lock.
3. SSE slot is released via `try_acquire_sse_slot/release_sse_slot` pair.
4. Fire-and-forget tasks continue in the background (intentional — we want persistence to complete).
5. The agent's `run()` generator is cancelled when nothing consumes it; `OperationCancelled` propagates; persistence writes *already submitted* to `fire_and_forget` drain on graceful shutdown.

**Risk:** If the client disconnects *just before* a fire-and-forget is scheduled (e.g., right after tool completes but before `complete_execution_part` is dispatched), the write never gets queued at all. This is a narrow race window.

**Risk:** If disconnect happens during `finally` on the dedup lock and the Redis release times out, the lock leaks until TTL expires. No fallback retry path.

## 5. Rolling-deploy scenario (SIGTERM → shutdown)

1. ALB sends SIGTERM to the pod.
2. Uvicorn stops accepting new connections ✓.
3. In-flight SSE streams continue until the generator exits or the 30s default graceful-shutdown timeout hits.
4. `app/lifespan.py` `finally` block fires: cancels worker tasks with 5s timeouts each, then `await drain_background_tasks(timeout=10.0)` gives fire-and-forget writes 10s to complete.
5. If an SSE stream is still emitting deltas at this point, there's no mechanism to gracefully abort it — uvicorn will close the connection when its shutdown timeout fires, and any fire-and-forget writes scheduled *after* the 10s drain won't have time to complete.

**Specific leak modes on un-graceful shutdown:**
- Tool-completion writes dispatched mid-shutdown lose the race.
- Dedup lock in Redis is released by `finally`, but if Redis I/O blocks past the shutdown deadline, lock leaks until TTL.
- SSE slot count is process-local and resets on restart — no leak across process boundaries.

## 6. The outbox proposal

**Shape of the fix for Tier-1 durability.** Keep this minimal — an explicit proposal for Justin sign-off, not a sprawling framework.

- **Storage:** a new table `persistence_outbox(id pk, tenant, target_table, target_pk, payload jsonb, enqueued_at, attempts, last_error)`. One row per pending write; deleted on success.
- **Write path:** replace `fire_and_forget(ExecutionService.complete_execution_part(...))` with `enqueue_outbox("complete_execution_part", payload)`. Same signature, sync write to outbox table, then fire-and-forget apply attempt. If the apply succeeds, delete the outbox row. If it fails or the process dies, the row persists.
- **Reconciler:** a background worker (new tenant-loop, same pattern as existing workers) polls the outbox every N seconds, applies pending rows via the same service method, increments `attempts`, backs off exponentially on repeated failures.
- **Scope:** start with the 3 fire-and-forget sites in Tier 1 (#1–#3 above). Title generation, memory scheduling, and other #5–#7 sites stay fire-and-forget-without-outbox — we can live without those on an OOM.
- **Effort:** ~M. Single migration, single new worker, swap 3 call sites.

Alternative considered: convert all 3 writes to `await`. Rejected because `complete_execution_part` currently happens *inside* the tool event yield loop and making it blocking would serialise tool completions for the client — the latency hit is visible to users.

## 7. Top-5 fixes, ranked

| Rank | Fix | Effort | Impact |
|---|---|---|---|
| 1 | Outbox for the 3 critical fire-and-forget writes (`complete_execution_part`, pre-tool reasoning, pre-tool text) | M | Closes the conversation-corruption window on rolling deploys. Prereq for any streaming fault-injection test. |
| 2 | Emit terminal `Event.error` on every unhandled exception in the SSE generator | S | Client-visible failure mode today is "connection closes silently"; fix is ~20 lines in the SSE generator wrapper. |
| 3 | Thread cancellation token into sub-agents so cancel-root cancels the whole tree | M | Today's partial cancellation wastes tenant budget and emits ghost tool calls. |
| 4 | Partial-artifact persistence on middleware failure (synthetic close tag + `status="incomplete"`) | M | Makes interrupted artifact drafts recoverable instead of silently lost. |
| 5 | Explicit shutdown hook to stop accepting *new* SSE streams N seconds before uvicorn's graceful timeout, and bump `drain_background_tasks` to 20s | S | Reduces the deploy-time drop window without adding complexity. |

## 8. Surprises

- **Sub-agent cancellation was not threaded through.** I expected cancellation to flow via `ExecutionContext.cancellation_token` — it mostly does, but sub-agents invoked via the fake-tool wrapper don't register with the root's call_id. The parent's cancel flag is visible to the parent's loop, not the child's. Fixable, but worth a dedicated test.
- **Artifact middleware's fallback is ungracefully lossy.** I expected a "raw content emitted + error logged" fallback. That's what happens — but the *partial buffer* is discarded before the fallback. We can recover the partial by persisting before the raw fallback.
- **`_stream_with_request_lock_release` `finally` handles Redis flakiness poorly.** If the Redis release call raises, the finally logs and swallows — the lock never gets released outside of TTL. Worth a belt-and-braces "set a short TTL on the lock as a backstop even if we also explicitly release" pattern.
