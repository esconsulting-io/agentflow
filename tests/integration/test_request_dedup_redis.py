from __future__ import annotations

import os
import uuid

import pytest

from config import settings as config_settings
from framework.utils import redis_pool, request_dedup

pytestmark = pytest.mark.integration
_CONFIGURED_REDIS_URL = os.getenv("REDIS_URL")


@pytest.mark.asyncio
async def test_real_redis_request_lock_isolates_scopes_and_releases(monkeypatch):
    redis_url = _CONFIGURED_REDIS_URL
    if not redis_url:
        pytest.skip("REDIS_URL required")

    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(config_settings, "REDIS_URL", redis_url)
    await redis_pool.close_shared_redis()

    unique = uuid.uuid4().hex
    tenant_id = f"request-dedup-{unique}"
    message_id = f"message-{unique}"
    scope_a = f"__agentflow_new_thread__:user-a:agent:MainAgent:{unique}"
    scope_b = f"__agentflow_new_thread__:user-b:agent:MainAgent:{unique}"

    try:
        assert (
            await request_dedup.try_acquire_request_lock(
                tenant_id=tenant_id,
                conversation_id=scope_a,
                message_id=message_id,
            )
            is True
        )
        assert (
            await request_dedup.try_acquire_request_lock(
                tenant_id=tenant_id,
                conversation_id=scope_a,
                message_id=message_id,
            )
            is False
        )
        assert (
            await request_dedup.try_acquire_request_lock(
                tenant_id=tenant_id,
                conversation_id=scope_b,
                message_id=message_id,
            )
            is True
        )

        await request_dedup.release_request_lock(tenant_id, scope_a, message_id)
        assert (
            await request_dedup.try_acquire_request_lock(
                tenant_id=tenant_id,
                conversation_id=scope_a,
                message_id=message_id,
            )
            is True
        )
    finally:
        await request_dedup.release_request_lock(tenant_id, scope_a, message_id)
        await request_dedup.release_request_lock(tenant_id, scope_b, message_id)
        await redis_pool.close_shared_redis()
