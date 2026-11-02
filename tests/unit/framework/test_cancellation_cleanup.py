import asyncio
import time

import pytest

from framework import cancellation

pytestmark = [pytest.mark.unit, pytest.mark.fast]


async def _clear_active_calls() -> None:
    async with cancellation._ACTIVE_CALLS_LOCK:
        cancellation.ACTIVE_CALLS.clear()


@pytest.fixture(autouse=True)
async def _clean_registry(monkeypatch: pytest.MonkeyPatch):
    async def _noop_delete(_call_id: str, _generation: str | None) -> None:
        return None

    await _clear_active_calls()
    monkeypatch.setattr(cancellation, "_retire_distributed_active_call", _noop_delete)
    yield
    await _clear_active_calls()


@pytest.mark.asyncio
async def test_cleanup_stale_calls_reaps_old_running_call():
    token = asyncio.Event()
    async with cancellation._ACTIVE_CALLS_LOCK:
        cancellation.ACTIVE_CALLS["long-running"] = cancellation._ActiveCall(
            token=token,
            registered_at=time.monotonic() - 3600,
            tenant="tenant-a",
            user_id="user-a",
        )

    cleaned = await cancellation.cleanup_stale_calls(max_age_seconds=1)

    assert cleaned == ["long-running"]
    assert token.is_set() is False
    assert await cancellation.is_call_active("long-running") is False


@pytest.mark.asyncio
async def test_cleanup_stale_calls_reaps_old_cancelled_call():
    token = asyncio.Event()
    token.set()
    async with cancellation._ACTIVE_CALLS_LOCK:
        cancellation.ACTIVE_CALLS["cancelled"] = cancellation._ActiveCall(
            token=token,
            registered_at=time.monotonic() - 3600,
            tenant="tenant-a",
            user_id="user-a",
        )

    cleaned = await cancellation.cleanup_stale_calls(max_age_seconds=1)

    assert cleaned == ["cancelled"]
    assert await cancellation.is_call_active("cancelled") is False
