import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from framework.models.approval_models import ApprovalRequest, ApprovalStatus
from framework.services.approval_redis_coordination import ApprovalRedisCoordinator, RemoteApprovalOutcome

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def approval_redis():
    url = os.environ.get("BUDGET_TEST_REDIS_URL")
    if not url:
        pytest.skip("BUDGET_TEST_REDIS_URL must point to disposable Redis")
    async with Redis.from_url(url, decode_responses=True) as redis:
        yield redis


async def test_remote_decision_cannot_follow_orphan_takeover(approval_redis):
    tenant = f"approval-proof-{uuid4().hex}"
    request = ApprovalRequest(
        id=uuid4().hex,
        tool_id="send-email",
        tool_name="send_email",
        arguments={"to": "alex@example.com"},
        conversation_id="conversation",
        user_id="auth0|alice",
        timeout_seconds=None,
    )
    owner = SimpleNamespace(_request_tenant=lambda _request_id: tenant)

    async def connection():
        return approval_redis

    cleanup = ApprovalRedisCoordinator(owner, coordination_required=lambda: True, get_redis=connection)
    request_key = cleanup.request_key(request.id, tenant)
    response_key = cleanup.response_key(request.id, tenant)

    class Takeover:
        def __getattr__(self, name):
            return getattr(approval_redis, name)

        async def expire_and_claim(self):
            await approval_redis.delete(request_key)
            assert await cleanup.claim_missing_for_orphan_batch([request]) == {request.id: True}

        async def get(self, key):
            value = await approval_redis.get(key)
            await self.expire_and_claim()
            return value

        async def eval(self, *args):
            await self.expire_and_claim()
            return await approval_redis.eval(*args)

    async def interrupted_connection():
        return Takeover()

    responder = ApprovalRedisCoordinator(owner, coordination_required=lambda: True, get_redis=interrupted_connection)
    try:
        assert await cleanup.store_request(request, ttl_seconds=300)
        outcome = await responder.respond(
            request=request,
            status=ApprovalStatus.APPROVED,
            approver_id=request.user_id,
            reason=None,
            modified_arguments=None,
        )
        assert outcome == RemoteApprovalOutcome.NO_OWNER
        assert await approval_redis.get(response_key) is None
    finally:
        await approval_redis.delete(request_key, response_key)


async def test_competing_decisions_keep_the_first_payload(approval_redis):
    tenant = f"approval-proof-{uuid4().hex}"
    request = ApprovalRequest(
        id=uuid4().hex,
        tool_id="send-email",
        tool_name="send_email",
        arguments={},
        user_id="auth0|alice",
        timeout_seconds=None,
    )

    async def connection():
        return approval_redis

    coordinator = ApprovalRedisCoordinator(
        SimpleNamespace(_request_tenant=lambda _request_id: tenant),
        coordination_required=lambda: True,
        get_redis=connection,
    )
    statuses = [ApprovalStatus.APPROVED, ApprovalStatus.DENIED]
    try:
        assert await coordinator.store_request(request, ttl_seconds=300)
        outcomes = await asyncio.gather(
            *(
                coordinator.respond(
                    request=request,
                    status=status,
                    approver_id=request.user_id,
                    reason=status.value,
                    modified_arguments=None,
                )
                for status in statuses
            )
        )
        assert sorted(outcomes) == [RemoteApprovalOutcome.ACCEPTED, RemoteApprovalOutcome.ALREADY_DECIDED]
        winner = await coordinator.peek_response(request.id)
        assert winner is not None
        assert winner.status == statuses[outcomes.index(RemoteApprovalOutcome.ACCEPTED)]
        assert winner.reason == winner.status.value
        assert 0 < await approval_redis.ttl(coordinator.response_key(request.id, tenant)) <= 300
    finally:
        await coordinator.delete_state(request.id)
