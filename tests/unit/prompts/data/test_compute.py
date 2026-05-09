"""Unit tests for the compute() Source helper."""

from __future__ import annotations

import inspect

import pytest

from framework.prompts.data import compute

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_compute_wraps_sync_callable() -> None:
    awaitable = compute(lambda: 7)
    assert inspect.isawaitable(awaitable)
    assert await awaitable == 7


async def test_compute_wraps_async_callable() -> None:
    async def producer() -> str:
        return "hello"

    awaitable = compute(producer)
    assert inspect.isawaitable(awaitable)
    assert await awaitable == "hello"


async def test_compute_async_callable_runs_lazily() -> None:
    """``compute()`` returns the coroutine without awaiting it."""
    started = False

    async def producer() -> int:
        nonlocal started
        started = True
        return 1

    awaitable = compute(producer)
    assert started is False
    assert await awaitable == 1
    assert started is True


async def test_compute_propagates_sync_exceptions() -> None:
    def producer() -> int:
        raise ValueError("nope")

    with pytest.raises(ValueError, match="nope"):
        await compute(producer)


async def test_compute_propagates_async_exceptions() -> None:
    async def producer() -> int:
        raise RuntimeError("async boom")

    with pytest.raises(RuntimeError, match="async boom"):
        await compute(producer)
