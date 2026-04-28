"""Fire-and-forget async task management.

Provides a single helper that replaces the repeated pattern of
``asyncio.create_task`` + strong-reference bookkeeping + done-callback
error logging scattered across the codebase.
"""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Module-level strong references so fire-and-forget tasks are not GC'd.
_background_tasks: set[asyncio.Task[Any]] = set()


def fire_and_forget(
    coro: Coroutine[Any, Any, Any],
    *,
    description: str,
    on_error: Callable[[Exception], None] | None = None,
) -> asyncio.Task[Any]:
    """Schedule *coro* as a fire-and-forget background task.

    The task is kept alive via a module-level strong reference and
    automatically cleaned up when it completes.  Exceptions are logged
    as warnings; if *on_error* is provided it is called **instead** of
    the default log so callers can record the failure in custom metrics.
    """
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is None:
            return
        if on_error is not None:
            try:
                on_error(exc)
            except (RuntimeError, ValueError, TypeError, OSError):
                logger.warning(f"Background task error handler failed ({description}): {exc}")
        else:
            logger.warning(f"Background task failed ({description}): {exc}")

    task.add_done_callback(_done)
    return task


async def drain_background_tasks(*, timeout: float = 10.0) -> None:
    """Wait for all in-flight fire_and_forget tasks to complete.

    Called from the application shutdown lifespan so a rolling deploy
    doesn't drop pending DB writes (assistant text segments, tool result
    persistence, attachment links, conversation titles, etc.) that were
    scheduled while the process was still draining HTTP connections.

    Tasks that finish within *timeout* run to completion. Anything still
    running at the timeout boundary is cancelled and awaited so it can
    unwind. Snapshot the set first — the done callback mutates it as
    tasks finish.

    Uses ``asyncio.wait`` rather than ``asyncio.wait_for(asyncio.gather(...))``
    because ``wait_for`` cancels its inner future on timeout, which
    propagates to every child task in the gather — including ones that
    were milliseconds from completing. ``wait`` returns a (done, pending)
    split without cancelling, so only the genuinely hung tasks are torn
    down.
    """
    pending = [t for t in _background_tasks if not t.done()]
    if not pending:
        return
    logger.info(f"Draining {len(pending)} background tasks (timeout={timeout}s)")
    _, still_running = await asyncio.wait(pending, timeout=timeout)
    if not still_running:
        logger.info(f"Background task drain complete ({len(pending)} tasks)")
        return
    logger.warning(f"Background task drain timed out after {timeout}s — cancelling {len(still_running)} stragglers")
    for t in still_running:
        t.cancel()
    await asyncio.gather(*still_running, return_exceptions=True)
