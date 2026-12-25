"""Real Redis proof that detached-run subscriber presence is recorded only where the idle watchdog reads it."""

from __future__ import annotations

import os
import uuid

import pytest
from redis.exceptions import ResponseError

from agentflow_core.execution import detached_run_state
from agentflow_core.utils import redis_pool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def detached_redis(monkeypatch):
    from agentflow_core.config import settings as config_settings

    monkeypatch.setattr(config_settings.settings, "REDIS_URL", os.environ["BUDGET_TEST_REDIS_URL"])
    redis_pool.reset_shared_redis()
    client = await redis_pool.get_shared_redis()
    assert client is not None
    yield client
    await redis_pool.close_shared_redis()


async def test_rejected_attach_raises_and_leaves_no_invisible_subscriber(detached_redis):
    root_call_id = f"detached-run-attach-{uuid.uuid4().hex}"
    key = detached_run_state._subscribers_key(root_call_id)
    # A string at the presence key makes Redis reject the sorted-set write with WRONGTYPE.
    await detached_redis.set(key, "not-a-sorted-set")
    try:
        try:
            outcome: str | ResponseError = await detached_run_state.attach_subscriber(root_call_id)
        except ResponseError as exc:
            outcome = exc
        await detached_redis.delete(key)
        count = await detached_run_state.subscriber_count(root_call_id)
        assert isinstance(outcome, ResponseError), (
            f"rejected attach reported success (token={outcome!r}) while subscriber_count={count}"
        )
        assert count == 0
        assert root_call_id not in detached_run_state._local.subscribers

        token = await detached_run_state.attach_subscriber(root_call_id)
        assert await detached_run_state.subscriber_count(root_call_id) == 1
        await detached_run_state.detach_subscriber(root_call_id, token)
        assert await detached_run_state.subscriber_count(root_call_id) == 0
    finally:
        await detached_run_state.clear_run_state(root_call_id)
