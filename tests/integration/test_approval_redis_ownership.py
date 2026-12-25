import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from sqlalchemy import delete

from agentflow_core.approvals.approval_redis_coordination import ApprovalRedisCoordinator, RemoteApprovalOutcome
from agentflow_core.models.approval_models import ApprovalRequest, ApprovalStatus
from tests.fixtures.prerequisites import require_env
from tests.fixtures.redis_scripts import RegisteredScriptRedis

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def approval_redis():
    url = require_env("BUDGET_TEST_REDIS_URL", "approval ownership tests write to a disposable Redis")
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

    class Takeover(RegisteredScriptRedis):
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


async def test_shared_poller_routes_durable_decisions_to_each_owned_tenant(
    approval_redis, processing_tenant, disposable_processing_tenant, monkeypatch
):
    from agentflow_core.artifacts.artifact_service import ArtifactService
    from agentflow_core.context.tool_context import service_principal_context
    from agentflow_core.database.connection import get_database, tenant_context
    from agentflow_core.database.migration_models import Conversation
    from agentflow_core.models.approval_models import ApprovalResponse
    from agentflow_core.tools import approval_manager as manager_module
    from agentflow_core.tools.approval_manager import ApprovalManager

    manager = ApprovalManager()

    async def get_redis():
        return approval_redis

    monkeypatch.setattr(manager_module, "get_shared_redis", get_redis)
    monkeypatch.setattr(manager.redis_coordination, "start", lambda: None)
    requests = []
    futures = []
    for tenant in (processing_tenant, disposable_processing_tenant):
        request = ApprovalRequest(
            id=str(uuid4()),
            tool_id="fixture-read",
            tool_name="fixture_read",
            arguments={},
            conversation_id=str(uuid4()),
            user_id=str(uuid4()),
            timeout_seconds=None,
        )
        async with tenant_context(tenant):
            with service_principal_context(tenant):
                db = await get_database()
                async with db.async_session_factory() as session:
                    session.add(
                        Conversation(
                            id=request.conversation_id,
                            origin_type="user_chat",
                            owner_user_id=request.user_id,
                            title="Owned approval routing proof",
                        )
                    )
                    await session.commit()
                futures.append(await manager.register_pending_request(request))
        requests.append((request, tenant))
        response = ApprovalResponse(request_id=request.id, status=ApprovalStatus.APPROVED, approver=request.user_id)
        await approval_redis.set(
            manager.redis_coordination.response_key(request.id, tenant), response.model_dump_json(), ex=60
        )
    try:
        async with tenant_context(processing_tenant):
            with service_principal_context(processing_tenant):
                await asyncio.wait_for(manager.redis_coordination.run(), timeout=10)
        assert [future.result().status for future in futures] == [ApprovalStatus.APPROVED] * 2
        for request, tenant in requests:
            async with tenant_context(tenant):
                with service_principal_context(tenant):
                    stored = await ArtifactService.get_approval_response(request.id)
                    assert stored is not None and stored.status == ApprovalStatus.APPROVED
                    other = next(candidate for candidate, owner in requests if owner != tenant)
                    assert await ArtifactService.get_approval_request(other.id) is None
    finally:
        for request, tenant in requests:
            async with tenant_context(tenant):
                with service_principal_context(tenant):
                    await manager.cleanup_request(request.id)
                    db = await get_database()
                    async with db.async_session_factory() as session:
                        await session.execute(delete(Conversation).where(Conversation.id == request.conversation_id))
                        await session.commit()
