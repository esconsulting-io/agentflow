"""A brand-new tenant's first chats are admitted under the default budgets with nothing pre-seeded.

Real migrated tenant database, real Redis admission and the real ``/agents/{id}/chat`` handler; only
the provider SDK is substituted. No funder authority or user projection exists before the first
request: the request path itself opens them.
"""

from __future__ import annotations

from datetime import datetime, timezone
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.app.asgi import app as production_app
from agentflow_core.app.endpoints import execution as execution_routes, shared as shared_endpoint
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.budget.funder_runtime import runtime_authority
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.config import settings as config
from agentflow_core.database.connection import get_database
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest_asyncio.fixture
async def first_chat(first_use_agent_runtime):
    state = first_use_agent_runtime
    app = FastAPI()
    app.include_router(execution_routes.router, prefix="/api/v1")
    for exc_class, handler in production_app.exception_handlers.items():
        app.add_exception_handler(exc_class, handler)
    principals = {"user": authenticated_principal_fixture(user_id=state.owner, tenant_name=state.tenant)}
    app.dependency_overrides[execution_routes.get_current_principal] = lambda: principals["user"]
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            yield client, state, principals
    finally:
        shared_endpoint.set_agent_registry(previous_registry)


async def _chat(client: httpx.AsyncClient, state, *, own_conversation: bool = True) -> dict:
    body = {"message": "Summarize the account.", "message_id": f"first_{uuid.uuid4().hex[:12]}", "stream": False}
    if own_conversation:
        body["conversation_id"] = state.cid
    response = await client.post(f"/api/v1/agents/{state.agent_id}/chat", json=body)
    await drain_background_tasks(timeout=30)
    assert response.status_code == 200, response.text
    return response.json()


def _user_counter(state, user_id: str) -> UserCounter:
    shard = TenantShardIdentity.from_tenant_database(
        environment=config.settings.ENVIRONMENT, tenant_database=state.tenant
    )
    return UserCounter(shard, datetime.now(timezone.utc).date().replace(day=1), user_id)


async def test_first_chats_of_new_users_in_a_new_tenant_are_admitted_and_counted(first_chat):
    client, state, principals = first_chat

    first = await _chat(client, state)
    assert first["run_status"] == "completed", first
    assert len(state.provider_calls) == 1
    async with (await get_database()).async_session_factory() as session:
        assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "active"
    users = UserRedisCounter(runtime_authority().redis)
    _, settled, reserved = await users.read(_user_counter(state, state.owner))
    assert settled > 0 and reserved == 0

    newcomer = canonical_test_user_id(f"first_use_newcomer_{uuid.uuid4().hex}")
    principals["user"] = authenticated_principal_fixture(user_id=newcomer, tenant_name=state.tenant)
    second = await _chat(client, state, own_conversation=False)
    assert second["run_status"] == "completed", second
    assert len(state.provider_calls) == 2
    _, newcomer_settled, _ = await users.read(_user_counter(state, newcomer))
    assert newcomer_settled > 0


async def test_lost_projection_with_recorded_spend_is_not_reopened_empty(first_chat):
    client, state, _ = first_chat
    assert (await _chat(client, state))["run_status"] == "completed"
    counter = _user_counter(state, state.owner)
    redis = runtime_authority().redis
    await redis.delete(*(counter.prefix + suffix for suffix in (":state", ":users", ":attempts")))

    refused = await _chat(client, state)

    assert refused["run_status"] == "failed", refused
    assert refused["error"]["error_category"] == "budget_enforcement"
    assert refused["error"]["error_message"] == "user_projection_missing"
    assert len(state.provider_calls) == 1
    assert await redis.hget(counter.prefix + ":recovery", "requested") == "1"
