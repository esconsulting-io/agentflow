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
                logger.warning("Background task error handler failed (%s): %s", description, exc)
        else:
            logger.warning("Background task failed (%s): %s", description, exc)

    task.add_done_callback(_done)
    return task
