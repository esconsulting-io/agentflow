"""Real Lua admission reports the binding limit without leaking rolled-back leases."""

from unittest.mock import AsyncMock, Mock
import uuid

import pytest
from redis.asyncio import Redis

from agentflow_core.streaming import capacity
from tests.fixtures.prerequisites import require_session_redis_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("scope", ["global", "tenant", "user"])
async def test_redis_capacity_diagnostic_and_rollback(monkeypatch, scope):
    redis = Redis.from_url(require_session_redis_url("SSE capacity is counted in a real Redis"))
    prefix = f"load-diagnostics-test:{uuid.uuid4().hex}"
    monkeypatch.setattr(capacity, "DISTRIBUTED_SSE_SLOT_KEY", prefix)
    monkeypatch.setattr(capacity, "get_shared_redis", AsyncMock(return_value=redis))
    limits = capacity.SseCapacityLimits(
        per_replica=5,
        fleet=1 if scope == "global" else 5,
        per_tenant=1 if scope == "tenant" else 5,
        per_user=1 if scope == "user" else 5,
    )
    diagnostic_log = Mock()
    monkeypatch.setattr(capacity.logger, "warning", diagnostic_log)
    tokens = None
    try:
        allowed, tokens = await capacity._try_acquire_distributed_sse_slot(
            limits=limits, tenant_id="tenant-a", user_id="user-a"
        )
        assert allowed is True
        assert tokens is not None and len(tokens) == 3
        assert await capacity._try_acquire_distributed_sse_slot(
            limits=limits, tenant_id="tenant-a", user_id="user-a"
        ) == (False, None)
        diagnostic_log.assert_called_once_with(
            "SSE admission refused",
            event="sse.capacity_rejected",
            data={"reason": f"{scope}_capacity", "active": 1, "limit": 1, "tenant_id": "tenant-a"},
        )
        for key, lease_id in tokens:
            assert await redis.zrange(key, 0, -1) == [lease_id.encode()]
        for token in tokens:
            await capacity._release_distributed_sse_slot(token)
        assert [await redis.exists(key) for key, _ in tokens] == [0, 0, 0]
    finally:
        if tokens:
            await redis.delete(*(key for key, _ in tokens))
        await redis.aclose()
