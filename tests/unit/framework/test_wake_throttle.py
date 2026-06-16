"""Unit tests for the interim child->parent wake throttling helpers.

Covers the per-conversation aggregate wake-budget counter: its key composition,
the Redis ``INCR`` + ``EXPIRE`` (so keys don't accumulate forever), the
local-fallback counter when Redis is unavailable, and the LRU bound on that
fallback so a long-lived process can't accumulate one counter per conversation.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.batch import wake_throttle
from framework.batch.wake_throttle import (
    _conversation_wake_key,
    increment_conversation_wake_count,
)

pytestmark = pytest.mark.unit


def test_wake_key_isolates_tenant_and_conversation():
    assert _conversation_wake_key("tenant-a", "conv-1") == "agentflow_conversation_wake_budget:tenant-a:conv-1"


def test_wake_key_missing_tenant_uses_placeholder():
    assert _conversation_wake_key(None, "conv-1") == "agentflow_conversation_wake_budget:dev:conv-1"


@pytest.fixture()
def _no_redis(monkeypatch):
    async def _none():
        return None

    monkeypatch.setattr(wake_throttle, "get_shared_redis", _none)
    wake_throttle._reset_for_testing()
    yield
    wake_throttle._reset_for_testing()


@pytest.mark.asyncio
async def test_local_counter_increments_monotonically(_no_redis):
    """Without Redis, the process-local counter bumps per call for the same key."""
    first = await increment_conversation_wake_count(tenant_id="t", conversation_id="conv-1")
    second = await increment_conversation_wake_count(tenant_id="t", conversation_id="conv-1")
    third = await increment_conversation_wake_count(tenant_id="t", conversation_id="conv-2")

    assert first == 1
    assert second == 2
    # A distinct conversation has its own counter.
    assert third == 1


@pytest.mark.asyncio
async def test_local_counter_is_lru_bounded(_no_redis, monkeypatch):
    """The process-local fallback is LRU-bounded so it can't grow without limit."""
    monkeypatch.setattr(wake_throttle, "_MAX_LOCAL_WAKE_COUNTS", 3)

    for i in range(5):
        await increment_conversation_wake_count(tenant_id="t", conversation_id=f"conv-{i}")

    assert len(wake_throttle._local_wake_counts) == 3
    # The most recent conversations are retained; the oldest were evicted.
    assert _conversation_wake_key("t", "conv-4") in wake_throttle._local_wake_counts
    assert _conversation_wake_key("t", "conv-0") not in wake_throttle._local_wake_counts


@pytest.mark.asyncio
async def test_redis_incr_sets_ttl():
    """When Redis is available, the counter uses INCR and sets an EXPIRE so the key
    does not live forever."""
    redis_client = MagicMock()
    redis_client.incr = AsyncMock(return_value=4)
    redis_client.expire = AsyncMock(return_value=True)

    async def _redis():
        return redis_client

    with patch.object(wake_throttle, "get_shared_redis", _redis):
        total = await increment_conversation_wake_count(tenant_id="t", conversation_id="conv-1")

    assert total == 4
    redis_client.incr.assert_awaited_once_with("agentflow_conversation_wake_budget:t:conv-1")
    redis_client.expire.assert_awaited_once_with(
        "agentflow_conversation_wake_budget:t:conv-1", wake_throttle._WAKE_COUNT_TTL_SECONDS
    )


@pytest.mark.asyncio
async def test_redis_error_falls_back_to_local_counter():
    """A Redis error must not drop the budget check — it degrades to the local
    counter so the cap is still enforced on this worker."""
    redis_client = MagicMock()
    redis_client.incr = AsyncMock(side_effect=RuntimeError("redis down"))

    async def _redis():
        return redis_client

    wake_throttle._reset_for_testing()
    try:
        with patch.object(wake_throttle, "get_shared_redis", _redis):
            total = await increment_conversation_wake_count(tenant_id="t", conversation_id="conv-1")
    finally:
        wake_throttle._reset_for_testing()

    assert total == 1
