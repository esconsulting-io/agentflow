"""Opt-in retries for database admission, before any transaction has started."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
import random
from typing import TypeVar

from framework.database.errors import DatabaseBusyError
from framework.logging.enhanced_logger import get_logger

_Result = TypeVar("_Result")
_retry_scope = ContextVar[str | None]("database_admission_retry_scope", default=None)
_MAX_ATTEMPTS = 5
_MAX_DELAY_SECONDS = 5
logger = get_logger()


@asynccontextmanager
async def retrying_database_admission(workflow: str) -> AsyncIterator[None]:
    token = _retry_scope.set(workflow)
    try:
        yield
    finally:
        _retry_scope.reset(token)


async def acquire_with_retry(acquire: Callable[[], Awaitable[_Result]]) -> _Result:
    workflow = _retry_scope.get()
    if workflow is None:
        return await acquire()

    for attempt in range(_MAX_ATTEMPTS):
        try:
            return await acquire()
        except DatabaseBusyError as exc:
            if attempt == _MAX_ATTEMPTS - 1 or exc.retry_after_seconds > _MAX_DELAY_SECONDS:
                raise
            delay = min(_MAX_DELAY_SECONDS, max(exc.retry_after_seconds, 2**attempt) + random.uniform(0, 0.25))
            logger.warning(
                "Retrying database admission",
                event="database.admission.retry",
                data={"workflow": workflow, "scope": exc.scope, "attempt": attempt + 1, "delay_seconds": delay},
            )
            await asyncio.sleep(delay)
    raise AssertionError("Database admission attempts must be positive")
