"""Owned async task helpers.

- ``bounded_gather``: fan out over many coroutines with at most N running at once (request-path fan-outs over rows,
  KBs, credentials). For a small fixed set of siblings use ``asyncio.TaskGroup``; for best-effort fan-outs isolate
  failures inside each child, or use ``asyncio.gather(..., return_exceptions=True)`` and check each result.
- ``await_cancellation_safe`` / ``cancel_and_drain``: finish durable work and stop owned tasks without swallowing
  cancellation.
- ``fire_and_forget``: schedule a detached coroutine, keep a strong reference until it finishes, log its failure,
  and drain outstanding tasks at shutdown.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
import itertools
import time
from typing import Any, Literal, TypeVar, overload

from agentflow_core.config.settings import settings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.loop_local import LoopLocal

logger = get_logger()

_T = TypeVar("_T")

# Strong references, per event loop, so fire-and-forget tasks are not GC'd; shutdown drains the running loop's.
_background_tasks: LoopLocal[set[asyncio.Task[Any]]] = LoopLocal(set)

_DRAIN_CANCEL_ROUNDS = 5


@overload
async def bounded_gather(
    *coroutines: Coroutine[Any, Any, _T], max_concurrent: int | None = None, return_exceptions: Literal[False] = False
) -> list[_T]: ...


@overload
async def bounded_gather(
    *coroutines: Coroutine[Any, Any, _T], max_concurrent: int | None = None, return_exceptions: Literal[True]
) -> list[_T | BaseException]: ...


@overload
async def bounded_gather(
    *coroutines: Coroutine[Any, Any, _T], max_concurrent: int | None = None, return_exceptions: bool
) -> list[_T | BaseException]: ...


async def bounded_gather(
    *coroutines: Coroutine[Any, Any, Any], max_concurrent: int | None = None, return_exceptions: bool = False
) -> list[Any]:
    """Run coroutines with at most ``max_concurrent`` in flight; results come back in input order.

    Unlike ``asyncio.gather`` over a comprehension, only ``max_concurrent`` tasks exist at a time, so a large input
    never opens that many connections or provider calls at once. On the first failure no new coroutine starts, the
    ones already running finish, the rest are closed unstarted, and the failure of the lowest input index is raised.
    Cancellation cancels the running children and waits for them before propagating.

    ``return_exceptions=True`` is the best-effort form: every coroutine runs, and a child's exception is returned in
    its slot (as ``asyncio.gather(..., return_exceptions=True)`` does), for the caller to check with ``isinstance``.

    ``max_concurrent`` defaults to ``settings.SEMAPHORE_LIMIT``.
    """
    limit = settings.SEMAPHORE_LIMIT if max_concurrent is None else max_concurrent
    if type(limit) is not int or limit <= 0:
        for coroutine in coroutines:
            coroutine.close()
        raise ValueError("max_concurrent must be a positive integer")

    pending = list(coroutines)
    results: list[Any] = [None] * len(pending)
    active: dict[asyncio.Task[Any], int] = {}
    failures: list[tuple[int, BaseException]] = []
    next_index = 0

    def admit() -> None:
        nonlocal next_index
        while not failures and next_index < len(pending) and len(active) < limit:
            task = asyncio.create_task(pending[next_index])
            active[task] = next_index
            next_index += 1

    admit()
    try:
        while active:
            done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                index = active.pop(task)
                # A failure is recorded, not raised, so active siblings settle before it propagates.
                error = asyncio.CancelledError() if task.cancelled() else task.exception()
                if error is None:
                    results[index] = task.result()
                elif return_exceptions:
                    results[index] = error
                else:
                    failures.append((index, error))
            admit()
    except BaseException:
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        raise
    finally:
        for coroutine in pending[next_index:]:
            coroutine.close()

    if failures:
        raise min(failures, key=lambda item: item[0])[1]
    return results


async def await_cancellation_safe(coroutine: Coroutine[Any, Any, Any]) -> Any:
    """Finish a durable coroutine, then preserve cancellation for its caller."""
    task = asyncio.create_task(coroutine)
    cancellation_received = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancellation_received = True
            if task.cancelled():
                raise
            if task.done():
                result = task.result()
                break
    if cancellation_received:
        raise asyncio.CancelledError
    return result


async def every(interval_seconds: float) -> AsyncIterator[int]:
    """Yield 1, 2, 3, ... once every ``interval_seconds``, forever: the loop of an owned ticker task.

    ``async for _tick in every(...)`` replaces a hand-rolled ``while True: await asyncio.sleep(...)`` (ASYNC-3); the
    task that runs it ends when its owner cancels it.
    """
    for tick in itertools.count(1):
        await asyncio.sleep(interval_seconds)
        yield tick


async def queue_items(queue: asyncio.Queue[_T]) -> AsyncIterator[_T]:
    """Yield each item put on ``queue``, forever: the loop of an owned forwarding task (ASYNC-3)."""
    for _ in itertools.count():
        yield await queue.get()


async def event_signals(event: asyncio.Event) -> AsyncIterator[None]:
    """Yield once each time ``event`` is set, clearing it first: the loop of an owned watcher task (ASYNC-3)."""
    for _ in itertools.count():
        await event.wait()
        event.clear()
        yield None


async def cancel_and_drain(tasks: Iterable[asyncio.Future[Any]]) -> None:
    """Cancel owned tasks and wait until each has finished its cleanup, even through repeated cancellation.

    A cancellation received while draining is re-raised once every task is done.
    """
    owned = tuple(tasks)
    for task in owned:
        task.cancel()

    async def drain() -> None:
        await asyncio.gather(*owned, return_exceptions=True)

    await await_cancellation_safe(drain())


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
    tasks = _background_tasks.get()
    tasks.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is None:
            return
        if on_error is not None and isinstance(exc, Exception):
            try:
                on_error(exc)
            except (RuntimeError, ValueError, TypeError, OSError):
                logger.warning(
                    f"Background task error handler failed ({description}): {exc}",
                    event="background_task.error_handler_failed",
                )
        else:
            logger.warning(f"Background task failed ({description}): {exc}", event="background_task.failed")

    task.add_done_callback(_done)
    return task


async def drain_background_tasks(*, timeout: float = 10.0) -> None:  # noqa: ASYNC109  # ASYNC-1[owned-deadline]: the function enforces this deadline itself
    """Wait for all in-flight fire_and_forget tasks to complete.

    Called from the application shutdown lifespan so a rolling deploy
    doesn't drop pending DB writes (assistant text segments, tool result
    persistence, attachment links, conversation titles, etc.) that were
    scheduled while the process was still draining HTTP connections.

    Tasks that finish within *timeout* run to completion. Anything still
    running at the timeout boundary is cancelled and awaited so it can
    unwind, as is anything it schedules while unwinding, for at most
    ``_DRAIN_CANCEL_ROUNDS`` rounds.

    Drains in rounds rather than from a single snapshot, because a draining
    task can schedule another one: the inline outbox apply runs its handler
    and then fire-and-forgets the handler's post-commit action (the stream
    wake, a child-message wake). Each round re-reads the task set, so a task
    created while an earlier round was waiting is also awaited. The deadline
    bounds the rounds, so a task that keeps scheduling successors cannot hold
    shutdown open.

    Uses ``asyncio.wait`` rather than ``asyncio.wait_for(asyncio.gather(...))``
    because ``wait_for`` cancels its inner future on timeout, which
    propagates to every child task in the gather — including ones that
    were milliseconds from completing. ``wait`` returns a (done, pending)
    split without cancelling, so only the genuinely hung tasks are torn
    down.
    """
    deadline = time.monotonic() + timeout
    drained = 0
    while True:
        # Re-read rather than reuse: the done callback removes finished tasks,
        # and a task that just finished may have added its successor.
        pending = [t for t in _background_tasks.get() if not t.done()]
        if not pending:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning(
                f"Background task drain timed out after {timeout}s — cancelling {len(pending)} stragglers",
                event="background_task.drain_timeout",
            )
            for _ in range(_DRAIN_CANCEL_ROUNDS):
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                # A cancelled task may schedule a successor while it unwinds.
                pending = [t for t in _background_tasks.get() if not t.done()]
                if not pending:
                    break
            return
        logger.info(f"Draining {len(pending)} background tasks ({remaining:.1f}s left)")
        drained += len(pending)
        await asyncio.wait(pending, timeout=remaining)
    if drained:
        logger.info(f"Background task drain complete ({drained} tasks)")
