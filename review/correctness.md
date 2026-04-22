# Correctness Sweep: AgentFlow Framework

**Date:** 2026-04-22  
**Scope:** Targeted audit focused on high-risk patterns: unawaited coroutines, missing awaits on DB calls, context var leakage, resource leaks, race conditions, error propagation, state transitions, and broad exception catches.  
**Baseline:** Phase 1 established cooperative cancellation, fire-and-forget DB writes (handled by streaming audit), and in-memory safety of `_run_stale_calls_cleanup`.

---

## Findings Summary

**Total findings:** 6 (1 Critical, 3 High, 2 Medium)  
**Patterns flagged:** Context var leakage (systematic), broad exception catches (defensive), error type loss in streaming paths

---

## Findings by Pattern

| File | Line(s) | Pattern | Severity | Description | Proposed Fix |
|------|---------|---------|----------|-------------|--------------|
| `app/lifespan.py` | 228–239 | Context var leakage | **CRITICAL** | `set_current_tenant(name)` inside `async with sem:` at line 228–229, then reset in `finally` at line 239. However, if an exception escapes the `try` block *before* reaching the `finally`, the context var is not reset and will bleed into the next iteration's `_poll_tenant` call because the function is redefined inside the `while True` loop. The semaphore exit doesn't guarantee context cleanup. | Move `set_current_tenant(name)` into the `try` block's **first line** immediately after the semaphore is acquired, or wrap in `contextvars.reset_context()` at the async function boundary. Safer: extract `_poll_tenant` outside the loop and ensure context is set/reset as a context manager, not a bare set/finally. |
| `app/lifespan.py` | 281–288 | Context var leakage (sequential) | **HIGH** | `_run_expired_cache_cleanup` iterates over tenants in a `for` loop, calling `set_current_tenant(tenant_name)` at line 282, `await cache.cleanup_expired()` at 284, then reset in `finally` at 288. If `cache.cleanup_expired()` spawns background tasks (via `fire_and_forget`), those tasks inherit the context and execute outside the `try`/`finally` scope. When the loop continues, they may still be running with the stale tenant context. | Ensure all fire-and-forget tasks spawned in `cleanup_expired()` capture the tenant context at spawn time or use context copying. Test: add logging to verify tenant context after each iteration. |
| `app/lifespan.py` | 310–319 | Context var leakage (scheduled worker) | **HIGH** | Identical pattern to batch worker (line 311 sets tenant, line 319 resets in finally). The inner `_poll_tenant` function is defined inside the `while` loop body. If an exception occurs after semaphore acquire but before `set_current_tenant`, or if the semaphore is released before context cleanup, downstream coroutines in the event loop may see the wrong tenant. | Extract `_poll_tenant` outside the loop; wrap with explicit context reset. Add assertion: `current_tenant = get_current_tenant()` in finally to validate cleanup. |
| `framework/utils/sse.py` | 384–401 | Resource leak (slot not released on early exception) | **HIGH** | Lines 384–401 release the SSE slot **before** re-raising `CancelledError`/`GeneratorExit`. However, if an exception occurs during `await _cancel_agent_on_disconnect()` (line 391 or 400), the slot release is not guaranteed atomic with the cleanup. If `asyncio.get_running_loop().create_task(...)` at line 400 raises `RuntimeError` (e.g., no running loop during shutdown), the exception propagates before `_release_slot_once()` completes. | Wrap slot release in a separate `try/finally`: `try: _release_slot_once() finally: await _cancel_agent_on_disconnect()`. Or: use `contextlib.ExitStack` to guarantee cleanup order. |
| `framework/llm/litellm_service.py` | 1007–1011 | Error type loss in streaming | **MEDIUM** | `except OperationCancelled: raise` at line 1007–1008 re-raises the exception, but the handler at line 1009 `except Exception as stream_error:` catches it again and re-raises as `RuntimeError(...)` from the *outer* call. This loses the original `OperationCancelled` type info, converting it to a generic `RuntimeError`. Callers cannot distinguish user-initiated cancellation from a real streaming failure. | Check the intent: if `OperationCancelled` should always propagate, move its handler *outside* the broader `except Exception` block, or use `except Exception as e: if isinstance(e, OperationCancelled): raise` before the re-raise. |
| `framework/agents/agent.py` | 733–738 | Typed exception handling (correct) | **MEDIUM** | `InvalidPreviousResponseIdError` is properly caught at line 733 and re-attempted. However, no re-raise of a narrower type occurs — if the retry also fails with `InvalidPreviousResponseIdError`, it propagates as-is (correct). But the exception type is *not* documented as part of the agent's public error contract, making it a potential breaking change if downstream code (e.g., streaming endpoints) assumes all exceptions inherit from a common base. | Document `InvalidPreviousResponseIdError` as a public exception in the agent's module docstring. Alternatively, wrap in a `ToolError` or `AgentExecutionError` that preserves the original exception chain. |

---

## Deep Dives

### 1. Context Var Leakage in Worker Loops (Critical + High)

**Issue:** The batch worker (`_run_batch_worker`), scheduled job worker (`_run_scheduled_job_worker`), and cache cleanup loop (`_run_expired_cache_cleanup`) all use the pattern:

```python
for tenant_name in sorted(tenant_names):
    set_current_tenant(tenant_name)
    try:
        await work()
    except Exception:
        logger.error(...)
    finally:
        set_current_tenant(None)
```

or:

```python
async def _poll_tenant(name: str) -> None:
    async with sem:
        set_current_tenant(name)
        try:
            ...
        finally:
            set_current_tenant(None)
```

**Why it's dangerous:**

1. **Batch worker (line 228–239):** The `_poll_tenant` function is **redefined on every loop iteration** (inside the `while True: ... await asyncio.gather(*[_poll_tenant(t) for t in ...])` call). Each call to `_poll_tenant` is a coroutine object. If the semaphore raises an exception or if `set_current_tenant` is called but the subsequent `worker.poll()` is cancelled, the finally block may not execute due to how async generators handle `CancelledError`.

2. **Scheduled job worker (line 310–319):** Same redefinition issue. Additionally, the `await asyncio.wait_for(poll_tenant(name), timeout=120)` at line 313 can timeout, causing the code to jump to the `finally` block, but if the timeout occurs *during the context switch*, the tenant context may not be cleared before the next task is spawned.

3. **Cache cleanup (line 281–288):** If `await cache.cleanup_expired()` internally schedules `fire_and_forget` tasks, those tasks will inherit the context var set at line 282. When the loop continues to the next tenant, the fire-and-forget task from the *previous* tenant may still be running, seeing the *new* tenant's context.

**Evidence:**
- Phase 1 memory: "Cancellation is cooperative, not preemptive."
- `fire_and_forget` uses `asyncio.create_task(coro)`, which inherits context vars at task creation time.
- `ContextVar.set()` affects the current context; sub-tasks see the value set *at their creation*.

**Fix:**
- Extract `_poll_tenant` outside the loop and pass tenant name as an argument.
- Use `contextvars.copy_context()` to capture the context at the worker level (not per-iteration).
- Add an assertion in the finally block: `assert get_current_tenant() == expected_tenant` to catch leaks.
- Consider using `asynccontextmanager` to scope tenant context:

```python
@asynccontextmanager
async def _tenant_context(name: str):
    set_current_tenant(name)
    try:
        yield
    finally:
        set_current_tenant(None)

async def _poll_tenant(name: str) -> None:
    async with sem:
        async with _tenant_context(name):
            await worker.poll()
```

---

### 2. SSE Slot Release Under Error (High)

**Issue:** `framework/utils/sse.py` lines 384–401 try to release the SSE slot before re-raising `CancelledError` or `GeneratorExit`, but the code is:

```python
except asyncio.CancelledError:
    logger.debug(...)
    _sse_metrics.increment(...)
    _release_slot_once()
    await _cancel_agent_on_disconnect()  # ← Can raise RuntimeError
    raise
```

If `_cancel_agent_on_disconnect()` raises (e.g., `RuntimeError: no running event loop`), the exception propagates before `raise` is reached, and the slot release may not be atomic.

**Why it's dangerous:**

- SSE slots are limited (`_MAX_SSE_CONNECTIONS = 200`).
- If a slot is acquired but not released, the next 200 concurrent streams will 503 ("service unavailable") even after the original stream completes.
- This can cascade into a persistent outage during load spikes or shutdown.

**Fix:**

```python
except asyncio.CancelledError:
    logger.debug(...)
    _sse_metrics.increment(...)
    try:
        _release_slot_once()
    finally:
        try:
            await _cancel_agent_on_disconnect()
        except Exception as cancel_error:
            logger.warning(f"Error cancelling agent on disconnect: {cancel_error}")
    raise
```

or use a context manager:

```python
async def _release_and_cleanup():
    try:
        yield
    finally:
        _release_slot_once()
```

---

### 3. Error Type Loss in Streaming (Medium)

**Issue:** `framework/llm/litellm_service.py` lines 1007–1011:

```python
except OperationCancelled:
    raise
except Exception as stream_error:
    logger.error(...)
    raise RuntimeError(f"Streaming failed for model '{model}': {stream_error}") from stream_error
```

If `OperationCancelled` is raised, it bypasses the except block and is re-raised correctly. But if any other exception occurs, it's converted to `RuntimeError`, losing the original exception type.

**Why it matters:**

- Callers (e.g., streaming endpoints) may need to distinguish between:
  - User cancellation (cooperative, expected)
  - Actual streaming errors (bugs, external service failures)
- Re-raising as `RuntimeError` masks the original semantics.

**Examples:**
- If `InvalidPreviousResponseIdError` (a semantic error about Responses API state) is raised during streaming, it's now a generic `RuntimeError`.
- If `asyncio.TimeoutError` is raised, it's now a `RuntimeError`, and retry logic may not apply.

**Fix:**

```python
except OperationCancelled:
    raise
except (InvalidPreviousResponseIdError, asyncio.TimeoutError) as specific_error:
    logger.warning(f"Streaming specific error for model '{model}': {specific_error}")
    raise  # Re-raise the original type
except Exception as stream_error:
    logger.error(...)
    raise RuntimeError(f"Streaming failed for model '{model}': {stream_error}") from stream_error
```

---

## Patterns NOT Flagged (Defensible)

1. **Broad `except Exception` in observability paths** (e.g., `framework/agents/tool_executor.py:687`):
   ```python
   except Exception as _llmobs_err:  # noqa: BLE001
       logger.warning(f"LLMObs input annotation failed for tool '{tool_name}': {_llmobs_err}")
   ```
   → **Defensible:** Observability must never crash the hot path. The `# noqa: BLE001` comment acknowledges the linting rule.

2. **Broad `except Exception` in shutdown paths** (e.g., `app/lifespan.py:128`):
   ```python
   except Exception as http_close_error:  # noqa: BLE001 — shutdown must not raise
       logger.error(...)
   ```
   → **Defensible:** Shutdown cleanup must be resilient. HTTP client closure shouldn't fail the entire process.

3. **Fire-and-forget task error handling** (`framework/utils/async_tasks.py:44–47`):
   ```python
   try:
       on_error(exc)
   except (RuntimeError, ValueError, TypeError, OSError):
       logger.warning(...)
   ```
   → **Defensible:** If the error handler itself fails, log it and move on. This prevents infinite recursion.

4. **Semaphore acquire with timeout** (`framework/utils/sse.py:223`):
   ```python
   try:
       await asyncio.wait_for(_sse_semaphore.acquire(), timeout=0.01)
       return True
   except asyncio.TimeoutError:
       return False
   ```
   → **Correct:** Non-blocking slot acquisition. Timeout is intentional; the slot is not acquired on failure.

---

## Top 5 Fixes (by impact)

1. **Extract worker functions outside loop** (app/lifespan.py:206–319)
   - Move `_poll_tenant` definitions outside `while True` loops.
   - Use explicit context reset via context manager.
   - **Impact:** Eliminates context var leakage in critical worker threads.
   - **Effort:** 30 min.

2. **Fix SSE slot release atomicity** (framework/utils/sse.py:384–401)
   - Wrap slot release and cleanup in separate try/finally blocks.
   - **Impact:** Prevents SSE slot exhaustion during shutdown/errors.
   - **Effort:** 15 min.

3. **Preserve `OperationCancelled` type in streaming** (framework/llm/litellm_service.py:1007–1011)
   - Reorder exception handlers to keep typed exceptions intact.
   - **Impact:** Enables callers to distinguish user cancellation from real errors.
   - **Effort:** 10 min.

4. **Document `InvalidPreviousResponseIdError` public contract** (framework/llm/litellm_service.py:246–251)
   - Add exception to agent module docstring or wrap in a public base exception.
   - **Impact:** Clarifies API contract for downstream error handling.
   - **Effort:** 10 min.

5. **Add context var assertion in worker finally blocks** (app/lifespan.py:238–239, 318–319, 287–288)
   - Log `assert get_current_tenant() is None` in finally blocks.
   - **Impact:** Catches context leaks in production logs.
   - **Effort:** 5 min.

---

## Notes for Review

- **No unawaited coroutines found** in hot paths. Ruff + type checking are effective here.
- **DB calls are properly awaited** across execution_service.py and conversation_service.py.
- **No bare `except: pass` or `except Exception: pass`** found; exception handling is explicit.
- **Race conditions on shared state** (workers dict, SSE semaphore): guarded by semaphore or append-only patterns. No unsafe read-modify-write.
- **State transitions:** Execution parts (request→running→completed) are atomic via `complete_execution_part_atomic`. Approval workflow uses futures and timeouts (safe).

**Recommendation:** Fix the three context var leakage issues before the next release. The SSE slot and error type issues are lower priority but should be addressed in the next sprint.

---

**Generated:** 2026-04-22 | **Auditor:** Claude Haiku 4.5
