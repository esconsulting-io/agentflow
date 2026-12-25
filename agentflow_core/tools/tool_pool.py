"""App-owned threadpool for blocking tool execution.

Blocking sync tools must run off the event loop, but they must NOT use the
asyncio default ThreadPoolExecutor: that pool (``min(32, cpu+4)`` ≈ 8–12
threads on prod) is shared by ``run_with_timeout`` and every other
``run_in_executor(None, …)``/``asyncio.to_thread`` call process-wide. A
dozen concurrent blocking sync tools (from any tenant) would saturate it and
starve all other loop-offloaded work — unrelated work may sit queued behind
tools and spend its timeout budget before a worker thread is available.

This module owns one dedicated, generously-sized executor for native sync tools
(``Tool._execute_function_directly``) behind ``get_tool_executor()``, so its
sizing and lifecycle live in exactly one place. JavaScript tools run on asyncio
SugarBun workers and Python analysis on its own worker pool; neither uses it.
The pool is created at application startup and shut down at teardown (see
``app.lifespan``); ``init_tool_pools`` is idempotent.

The finite bound also limits abandoned threads: sync tools run on threads
that cannot be cancelled, so when a tool call is cancelled or times out the
worker keeps running until the underlying function
returns. A bounded pool caps how many such leaked/abandoned threads can
accumulate. This is best-effort backpressure only — threads are never
forcibly killed.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
from typing import cast

from agentflow_core.config.settings import TOOL_THREADPOOL_MAX_WORKERS
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tools.sandbox.sugarbun_pool import shutdown_sugarbun_worker_pool
from agentflow_core.tools.sandbox.worker_pool import shutdown_sandbox_worker_pool

logger = get_logger()

_tool_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def init_tool_pools() -> None:
    """Eagerly create the tool executor at application startup.

    Idempotent. The accessors create the pool lazily on first use too (so
    tests and non-server entrypoints that execute a tool never silently fall
    back to the default executor), but the server calls this explicitly so
    pool construction and the sizing log line happen at a deterministic point
    in the lifespan rather than on the first user's request.
    """
    get_tool_executor()
    logger.info(f"Tool threadpool initialized (native={TOOL_THREADPOOL_MAX_WORKERS})")


def get_tool_executor() -> ThreadPoolExecutor:
    """Return the shared executor for native blocking sync tools."""
    # allow[ASYNC-3/module-global-state:process-singleton]: thread pool, locked creation; reset=shutdown_tool_pools
    global _tool_executor
    if _tool_executor is None:
        with _executor_lock:
            if _tool_executor is None:
                _tool_executor = ThreadPoolExecutor(
                    max_workers=TOOL_THREADPOOL_MAX_WORKERS,
                    thread_name_prefix="tool",
                )
    return _tool_executor


async def shutdown_tool_pools(timeout: float = 5.0) -> None:  # noqa: ASYNC109  # ASYNC-1[owned-deadline]: thread drain window, not a cancel scope
    """Shut down the tool executor and the sandbox worker pools at application teardown.

    ``cancel_futures=True`` drops work that hasn't started a thread yet.
    Threads already running an uncancellable sync tool are given a bounded
    drain window, but shutdown never creates a helper thread that can remain
    blocked behind a hung tool after this coroutine returns.
    """
    # allow[ASYNC-3/module-global-state:process-singleton]: the reset hook itself; reset=shutdown_tool_pools
    global _tool_executor
    with _executor_lock:
        executor = _tool_executor
        _tool_executor = None

    if executor is not None:
        raw_threads = getattr(executor, "_threads", None)
        threads = tuple(cast("set[threading.Thread]", raw_threads)) if raw_threads is not None else ()
        executor.shutdown(wait=False, cancel_futures=True)
        deadline = asyncio.get_running_loop().time() + max(0.0, timeout)
        while any(thread.is_alive() for thread in threads):
            if asyncio.get_running_loop().time() >= deadline:
                logger.warning(
                    f"Timed out draining tool threadpool after {timeout:.1f}s", event="tool.pool.drain_timeout"
                )
                break
            await asyncio.sleep(0.01)

    logger.info("Tool threadpool shut down")

    await shutdown_sugarbun_worker_pool()
    await shutdown_sandbox_worker_pool()
