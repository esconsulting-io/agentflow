"""Unit tests for SSE slot acquisition helpers."""

import asyncio

import pytest

from framework.utils import sse as sse_utils

pytestmark = [pytest.mark.unit]


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_succeeds_when_capacity_available(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    acquired = await sse_utils.try_acquire_sse_slot()

    assert acquired is True
    assert semaphore.locked() is True


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_returns_false_when_at_capacity(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()  # exhaust available capacity
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    acquired = await asyncio.wait_for(sse_utils.try_acquire_sse_slot(), timeout=0.05)

    assert acquired is False
    assert semaphore.locked() is True


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_uses_non_zero_timeout_with_wait_for(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    original_wait_for = sse_utils.asyncio.wait_for

    async def _guarded_wait_for(awaitable, timeout):
        # Simulate Python 3.14 zero-timeout behavior: timeout=0.0 can fail
        # even when semaphore capacity is available.
        if timeout == 0.0:
            raise asyncio.TimeoutError()
        return await original_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(sse_utils.asyncio, "wait_for", _guarded_wait_for)

    acquired = await sse_utils.try_acquire_sse_slot()

    assert acquired is True


@pytest.mark.asyncio
async def test_release_sse_slot_allows_next_acquire(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    assert await sse_utils.try_acquire_sse_slot() is True
    assert await sse_utils.try_acquire_sse_slot() is False

    sse_utils.release_sse_slot()

    assert await sse_utils.try_acquire_sse_slot() is True
