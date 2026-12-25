"""Opt-in retries for database admission, before any transaction has started."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import random
from typing import TypeVar

from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.observability.enhanced_logger import get_logger

_Result = TypeVar("_Result")
_retry_scope = ContextVar[str | None]("database_admission_retry_scope", default=None)
# How long opted-in work keeps asking for admission. A background run that waits keeps its paid answers; one that
# gives up loses them.
_RETRY_SECONDS = 150
# Each attempt already queues for a slot up to the admission timeout, so the pause between attempts stays short: a
# long pause would leave the queue and idle while slots free up.
_PAUSE_SECONDS = 0.1
_MAX_RETRY_AFTER_SECONDS = 5
logger = get_logger()


@dataclass
class _InteractiveRetry:
    workflow: str
    used: bool = False


_interactive_retry = ContextVar[_InteractiveRetry | None]("interactive_admission_retry", default=None)


@asynccontextmanager
async def interactive_admission_retry(workflow: str) -> AsyncIterator[None]:
    """Share one extra admission attempt across one operation and its concurrent tasks."""
    if _interactive_retry.get() is not None:
        yield
        return
    token = _interactive_retry.set(_InteractiveRetry(workflow))
    try:
        yield
    finally:
        _interactive_retry.reset(token)


@asynccontextmanager
async def retrying_database_admission(workflow: str) -> AsyncIterator[None]:
    token = _retry_scope.set(workflow)
    try:
        yield
    finally:
        _retry_scope.reset(token)


def retrying_admission_active() -> bool:
    """Whether the current task waits out database admission refusals instead of failing on the first one."""
    return _retry_scope.get() is not None


async def acquire_with_retry(acquire: Callable[[], Awaitable[_Result]], *, nested: bool = False) -> _Result:
    workflow = _retry_scope.get()
    interactive = _interactive_retry.get() if workflow is None and not nested else None
    if workflow is None and interactive is None:
        return await acquire()

    if interactive is not None:
        workflow = interactive.workflow
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _RETRY_SECONDS
    refusals = 0
    while True:
        try:
            return await acquire()
        except DatabaseBusyError as exc:
            if loop.time() >= deadline or exc.retry_after_seconds > _MAX_RETRY_AFTER_SECONDS:
                raise
            if interactive is not None:
                if interactive.used:
                    logger.warning(
                        "Interactive database admission exhausted",
                        event="database.admission.exhausted",
                        data={"scope": exc.scope},
                    )
                    raise
                interactive.used = True
            refusals += 1
            if refusals == 1 or refusals % 10 == 0:
                logger.warning(
                    "Retrying database admission",
                    event="database.admission.retry",
                    data={"workflow": workflow, "scope": exc.scope, "refusals": refusals},
                )
            await asyncio.sleep(_PAUSE_SECONDS + random.uniform(0, _PAUSE_SECONDS))
