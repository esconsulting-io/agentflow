"""Real Lua admission reports the binding limit without leaking rolled-back leases."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

import pytest
from redis.asyncio import Redis

from framework.utils import sse

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
_REDIS_URL = os.getenv("REDIS_URL")


@pytest.mark.parametrize("batched", [True, False])
@pytest.mark.parametrize("scope", ["global", "tenant", "user"])
async def test_redis_capacity_diagnostic_and_rollback(monkeypatch, scope, batched):
    if not _REDIS_URL:
        pytest.skip("REDIS_URL required")
    redis = Redis.from_url(_REDIS_URL)
    prefix = f"load-diagnostics-test:{uuid.uuid4().hex}"
    monkeypatch.setattr(sse, "_DISTRIBUTED_SSE_SLOT_KEY", prefix)
    client = (
        redis
        if batched
        else SimpleNamespace(
            eval=redis.eval, zrem=redis.zrem, zcard=redis.zcard, expire=redis.expire, delete=redis.delete
        )
    )
    monkeypatch.setattr(sse, "_get_sse_redis", AsyncMock(return_value=client))
    for name, dimension in (
        ("_MAX_SSE_CONNECTIONS", "global"),
        ("_MAX_SSE_CONNECTIONS_PER_TENANT", "tenant"),
        ("_MAX_SSE_CONNECTIONS_PER_USER", "user"),
    ):
        monkeypatch.setattr(sse, name, 1 if scope == dimension else 5)
    diagnostic_log = Mock()
    monkeypatch.setattr(sse.logger, "warning", diagnostic_log)
    tokens = None
    try:
        allowed, tokens = await sse._try_acquire_distributed_sse_slot(tenant_id="tenant-a", user_id="user-a")
        assert allowed is True
        assert tokens is not None and len(tokens) == 3
        assert await sse._try_acquire_distributed_sse_slot(tenant_id="tenant-a", user_id="user-a") == (False, None)
        diagnostic_log.assert_called_once_with(
            "SSE admission refused",
            event="sse.capacity_rejected",
            data={"reason": f"{scope}_capacity", "active": 1, "limit": 1, "tenant_id": "tenant-a"},
        )
        for key, lease_id in tokens:
            assert await redis.zrange(key, 0, -1) == [lease_id.encode()]
        for token in tokens:
            await sse._release_distributed_sse_slot(token)
        assert [await redis.exists(key) for key, _ in tokens] == [0, 0, 0]
    finally:
        if tokens:
            await redis.delete(*(key for key, _ in tokens))
        await redis.aclose()
