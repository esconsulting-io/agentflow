"""Budget caps saved through the admin API refuse real chat turns before any provider call.

A real funded tenant database, real Redis admission, the real ``/admin/budget`` and
``/agents/{id}/chat`` handlers and the production exception handlers; only the provider
SDK is substituted.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.app.asgi import app as production_app
from agentflow_core.app.endpoints import (
    budget as budget_endpoint,
    execution as execution_routes,
    llm as llm_endpoint,
    shared as shared_endpoint,
)
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.budget.funder_runtime import load_runtime_fence, runtime_authority
from agentflow_core.database.connection import get_database
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest_asyncio.fixture
async def budget_chat(funded_agent_runtime, funded_processing_tenant, monkeypatch):
    """One HTTP client serving the admin budget API and agent chat for a funded tenant."""
    state = funded_agent_runtime
    context, _, _ = funded_processing_tenant
    app = FastAPI()
    app.include_router(execution_routes.router, prefix="/api/v1")
    app.include_router(budget_endpoint.router, prefix="/api/v1")
    app.include_router(llm_endpoint.router, prefix="/api/v1")
    for exc_class, handler in production_app.exception_handlers.items():
        app.add_exception_handler(exc_class, handler)
    chatter = authenticated_principal_fixture(user_id=state.owner, tenant_name=state.tenant)
    admin = authenticated_principal_fixture(
        user_id=f"budget-admin-{uuid.uuid4().hex}",
        tenant_name=state.tenant,
        token_scopes=["agentflow:admin"],
        runtime_budget_context=context,
    )
    app.dependency_overrides[execution_routes.get_current_principal] = lambda: chatter
    app.dependency_overrides[llm_endpoint.get_current_principal] = lambda: chatter
    app.dependency_overrides[budget_endpoint.resolve_scoped_budget_principal] = lambda: admin
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            yield client, state, context
    finally:
        shared_endpoint.set_agent_registry(previous_registry)


async def _chat(client: httpx.AsyncClient, state, *, stream: bool) -> httpx.Response:
    response = await client.post(
        f"/api/v1/agents/{state.agent_id}/chat",
        json={
            "message": "Summarize the account.",
            "conversation_id": state.cid,
            "message_id": f"budget_{uuid.uuid4().hex[:12]}",
            "stream": stream,
        },
    )
    await drain_background_tasks(timeout=30)
    return response


async def _ledger() -> dict[str, int]:
    async with (await get_database()).async_session_factory() as session:
        phases = dict(
            (
                await session.execute(sa.text("SELECT phase, count(*) FROM provider_attempt_evidence GROUP BY phase"))
            ).all()
        )
        usage = await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events"))
    return {**phases, "usage_events": usage}


async def _funder_exposure(context):
    fence = await load_runtime_fence(
        (await get_database()).async_session_factory, context=context, instant=datetime.now(timezone.utc)
    )
    state = await runtime_authority().read(fence)
    return state.reserved_usd, state.active_attempts


_REFUSALS = {
    "tenant": ("BudgetLimitReached", "tenant_budget", "budget_limit_reached", "The monthly AI budget"),
    "user": ("UserBudgetLimitReached", "user_budget", "user_budget_limit_reached", "Your monthly AI budget"),
}


def _assert_chat_refused(response: httpx.Response, *, stream: bool, refusal: str) -> None:
    """The agent chat surface reports a failed run with the classified budget error."""
    error_type, category, _, message = _REFUSALS[refusal]
    assert response.status_code == 200, response.text
    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        errors = [event["content"] for event in events if event.get("type") == "error"]
        assert len(errors) == 1, response.text
        error = errors[0]
    else:
        body = response.json()
        assert body["run_status"] == "failed", body
        error = body["error"]
    assert (error["error_type"], error["error_category"], error["error_source"], error["retryable"]) == (
        error_type,
        category,
        "agentflow",
        False,
    )
    assert error["error_message"].startswith(message)


async def _assert_llm_chat_refused(client: httpx.AsyncClient, *, refusal: str) -> None:
    """The direct LLM endpoint maps the same refusal to the production 429 contract."""
    _, category, code, _ = _REFUSALS[refusal]
    response = await client.post(
        "/api/v1/llm/chat",
        json={"messages": [{"role": "user", "content": "hello"}], "model": "openai/gpt-5.4", "stream": False},
    )
    assert response.status_code == 429, response.text
    body = response.json()
    assert (body["error"], body["error_category"], body["error_source"], body["retryable"]) == (
        code,
        category,
        "agentflow",
        False,
    )
    assert int(response.headers["retry-after"]) >= 1


async def test_admin_budgets_refuse_chat_before_provider_dispatch_and_hold_nothing(budget_chat, monkeypatch):
    client, state, context = budget_chat
    completion = AsyncMock(side_effect=AssertionError("a refused request reached the provider SDK"))
    monkeypatch.setattr("agentflow_core.llm.providers.litellm_transport.litellm.acompletion", completion)

    accepted = await _chat(client, state, stream=False)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["run_status"] == "completed", accepted.text
    assert len(state.provider_calls) == 1
    settled = await _ledger()
    assert settled["usage_events"] == 1
    assert await _funder_exposure(context) == (0, 0)

    lowered = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": "0.0001", "reason": "refusal QA"})
    assert lowered.status_code == 200, lowered.text
    for stream in (False, True):
        _assert_chat_refused(await _chat(client, state, stream=stream), stream=stream, refusal="tenant")
    await _assert_llm_chat_refused(client, refusal="tenant")
    assert len(state.provider_calls) == 1
    after_tenant = await _ledger()
    assert after_tenant == {**settled, "rejected": settled.get("rejected", 0) + 3}
    assert await _funder_exposure(context) == (0, 0)

    restored = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": "1000", "reason": "refusal QA"})
    assert restored.status_code == 200, restored.text
    user_cap = await client.put(
        "/api/v1/admin/budget/users",
        json={"user_id": state.owner, "user_cap_usd": "0.01", "reason": "refusal QA"},
    )
    assert user_cap.status_code == 200, user_cap.text
    _assert_chat_refused(await _chat(client, state, stream=False), stream=False, refusal="user")
    await _assert_llm_chat_refused(client, refusal="user")
    assert len(state.provider_calls) == 1
    assert await _ledger() == {**after_tenant, "rejected": after_tenant["rejected"] + 2}
    assert await _funder_exposure(context) == (0, 0)
    completion.assert_not_awaited()

    raised = await client.put(
        "/api/v1/admin/budget/users",
        json={"user_id": state.owner, "user_cap_usd": "1000", "reason": "refusal QA"},
    )
    assert raised.status_code == 200, raised.text
    resumed = await _chat(client, state, stream=False)
    assert resumed.json()["run_status"] == "completed", resumed.text
    assert len(state.provider_calls) == 2
