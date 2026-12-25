"""Local provider capacity shared by interactive chat and background model work."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from weakref import WeakValueDictionary

from agentflow_core.database.job_control.job_claim import current_job_claim

_bulk_provider_work = ContextVar("bulk_provider_work", default=False)


@contextmanager
def bulk_provider_work() -> Iterator[None]:
    token = _bulk_provider_work.set(True)
    try:
        yield
    finally:
        _bulk_provider_work.reset(token)


class ProviderCapacity:
    """Reserve capacity for other tenants and for foreground calls from the same tenant."""

    def __init__(self, total: int) -> None:
        if total < 1:
            raise ValueError("LLM concurrency limit must be positive")
        self.total = asyncio.BoundedSemaphore(total)
        self._tenant_limit = max(1, (total + 1) // 2)
        self._background = asyncio.BoundedSemaphore(max(1, total - self._tenant_limit))
        self._tenants: WeakValueDictionary[tuple[str | None, bool], asyncio.BoundedSemaphore] = WeakValueDictionary()

    def _tenant_slots(self, tenant_id: str | None, *, background: bool) -> asyncio.BoundedSemaphore:
        key = (tenant_id, background)
        semaphore = self._tenants.get(key)
        if semaphore is None:
            limit = max(1, self._tenant_limit - 1) if background else self._tenant_limit
            semaphore = self._tenants[key] = asyncio.BoundedSemaphore(limit)
        return semaphore

    @asynccontextmanager
    async def slot(self, tenant_id: str | None) -> AsyncIterator[ExitStack]:

        lanes = []
        if _bulk_provider_work.get() or current_job_claim() is not None:
            lanes.extend((self._tenant_slots(tenant_id, background=True), self._background))
        lanes.extend((self._tenant_slots(tenant_id, background=False), self.total))
        with ExitStack() as acquired:
            for semaphore in lanes:
                await semaphore.acquire()
                acquired.callback(semaphore.release)
            yield acquired
