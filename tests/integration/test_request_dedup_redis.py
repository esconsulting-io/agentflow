from __future__ import annotations

import uuid

import pytest

from agentflow_core.config import settings as config_settings
from agentflow_core.execution import request_lock
from agentflow_core.utils import redis_pool
from tests.fixtures.prerequisites import require_session_redis_url

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_real_redis_request_lock_isolates_scopes_and_releases(monkeypatch):
    redis_url = require_session_redis_url("request locks are held in a real Redis")

    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", redis_url)
    await redis_pool.close_shared_redis()

    unique = uuid.uuid4().hex
    tenant_id = f"request-dedup-{unique}"
    message_id = f"message-{unique}"
    scope_a = f"__agentflow_new_thread__:user-a:agent:MainAgent:{unique}"
    scope_b = f"__agentflow_new_thread__:user-b:agent:MainAgent:{unique}"

    leases = []
    try:
        lease_a = await request_lock.try_acquire_request_lock(
            tenant_id=tenant_id,
            conversation_id=scope_a,
            message_id=message_id,
        )
        assert lease_a is not None
        leases.append(lease_a)
        assert (
            await request_lock.try_acquire_request_lock(
                tenant_id=tenant_id,
                conversation_id=scope_a,
                message_id=message_id,
            )
            is None
        )
        lease_b = await request_lock.try_acquire_request_lock(
            tenant_id=tenant_id,
            conversation_id=scope_b,
            message_id=message_id,
        )
        assert lease_b is not None
        leases.append(lease_b)

        await lease_a.release()
        lease_a_again = await request_lock.try_acquire_request_lock(
            tenant_id=tenant_id,
            conversation_id=scope_a,
            message_id=message_id,
        )
        assert lease_a_again is not None
        leases.append(lease_a_again)
    finally:
        for lease in leases:
            await lease.release()
        await redis_pool.close_shared_redis()
