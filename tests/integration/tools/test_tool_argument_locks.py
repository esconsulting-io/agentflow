"""A workspace argument lock through the real tools and non-stream ``/chat`` endpoints over PostgreSQL and Redis.

Only the provider SDK is substituted. The lock is saved and cleared through ``PATCH /tools/{id}`` between turns of
one cached agent. In the locked turn the scripted model first supplies the locked argument, then calls the tool
without it; the assertions read the provider requests the agent sent and the tool rows the turn persisted.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
import httpx
import pytest
import sqlalchemy as sa

from app.endpoints import execution as execution_endpoint, shared as shared_endpoint, tools as tools_endpoint
from app.middleware.auth0_middleware import get_current_user
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.database.connection import get_database
from framework.services.tool_service import ToolService
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_chat_turn_admission import _post

pytestmark = [pytest.mark.integration, pytest.mark.database]

_SUPPLIED_LOCKED = {"number1": 6, "number2": 7, "operator": "+"}
_WITHOUT_LOCKED = {"number1": 6, "number2": 7}


def _scripted_provider(requests: list[dict], script: list[dict]):
    """A Responses stream that answers each request with the next scripted calculator call, then with text."""

    async def provider_stream(**kwargs):
        requests.append(kwargs)
        arguments = script.pop(0) if script else None

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_{uuid.uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            if arguments is not None:
                item_id = f"fc_{uuid.uuid4().hex}"
                item = {"type": "function_call", "call_id": f"call_{uuid.uuid4().hex}", "id": item_id}
                item["name"] = "calculator"
                yield SimpleNamespace(
                    type="response.output_item.added",
                    output_index=0,
                    item=SimpleNamespace(**item, arguments="", model_dump=lambda: {**item, "arguments": ""}),
                )
                yield SimpleNamespace(
                    type="response.function_call_arguments.done",
                    output_index=0,
                    item_id=item_id,
                    arguments=json.dumps(arguments),
                )
            else:
                yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Done.")
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    return provider_stream


def _offered(request: dict, tool_name: str) -> dict:
    """The parameter schema one provider request offers the model for ``tool_name``."""
    (tool,) = [tool for tool in request["tools"] if tool.get("name") == tool_name]
    return tool["parameters"]


async def test_lock_saved_through_the_api_reaches_a_cached_agent_and_is_enforced_until_cleared(
    funded_agent_runtime, processing_tool_catalog, monkeypatch
):
    """Fails when a lock saved by ``PATCH /tools/{id}`` does not reach an agent cached before the save, when the
    model's request offers a locked argument, when a supplied locked argument runs, when a call without it does not
    run with the workspace's value, or when clearing the lock does not restore the argument."""
    state = funded_agent_runtime
    db = await get_database()
    calculator = await ToolService.get_tool_by_name("calculator")
    canvas = await ToolService.get_tool_by_name("create_html_canvas")
    assert calculator is not None and canvas is not None
    await db.assign_tool_to_agent(state.agent_id, calculator.id)
    await db.assign_tool_to_agent(state.agent_id, canvas.id)
    requests: list[dict] = []
    script: list[dict] = []
    monkeypatch.setattr("framework.llm.litellm_service._litellm_any.aresponses", _scripted_provider(requests, script))
    app = FastAPI()
    app.include_router(execution_endpoint.router, prefix="/api/v1")
    app.include_router(tools_endpoint.router, prefix="/api/v1")
    owner = authenticated_principal_fixture(user_id=state.owner, tenant_name=state.tenant)
    admin = authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        tenant_name=state.tenant,
        principal_type="user",
        token_scopes=[],
    )
    app.dependency_overrides[execution_endpoint.get_current_principal] = lambda: owner
    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    registry = DatabaseBackedRegistry()
    shared_endpoint.set_agent_registry(registry)

    # The save's own cache invalidation only reaches the replica that handled it. It is switched off here so the
    # turn after the save proves what every other replica relies on: a cached agent is revalidated against the
    # live tool policy fingerprint, which covers the lock.
    async def no_local_invalidation(**_: object) -> None:
        return None

    monkeypatch.setattr(tools_endpoint, "invalidate_tenant_runtime_caches", no_local_invalidation)

    async def turn(client: httpx.AsyncClient) -> list[dict]:
        sent = len(requests)
        response = await _post(client, state.agent_id, state.cid, f"up_{uuid.uuid4().hex[:12]}", stream=False)
        assert response.status_code == 200, response.text
        await drain_background_tasks(timeout=30)
        return requests[sent:]

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            (unlocked,) = await turn(client)
            built_before_save = await registry.get_agent_by_id(state.agent_id)
            assert await registry.get_agent_by_id(state.agent_id) is built_before_save
            saved = await client.patch(f"/api/v1/tools/{calculator.id}", json={"locked_arguments": {"operator": "*"}})
            assert saved.status_code == 200, saved.text
            script.extend([_SUPPLIED_LOCKED, _WITHOUT_LOCKED])
            locked = await turn(client)
            assert await registry.get_agent_by_id(state.agent_id) is not built_before_save
            cleared = await client.patch(f"/api/v1/tools/{calculator.id}", json={"locked_arguments": {}})
            assert cleared.status_code == 200, cleared.text
            (restored,) = await turn(client)
    finally:
        shared_endpoint.set_agent_registry(previous_registry)

    assert sorted(_offered(unlocked, "calculator")["properties"]) == ["number1", "number2", "operator"]
    assert len(locked) == 3
    assert sorted(_offered(locked[0], "calculator")["properties"]) == ["number1", "number2"]
    assert _offered(locked[0], "calculator")["required"] == ["number1"]
    assert sorted(_offered(restored, "calculator")["properties"]) == ["number1", "number2", "operator"]
    # A model argument is offered as a plain string: the catalog is not enumerated in every request.
    offered_model = _offered(unlocked, "create_html_canvas")["properties"]["model"]
    assert offered_model["type"] == ["string", "null"]
    assert "enum" not in json.dumps(offered_model)

    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                sa.text(
                    "SELECT part_type, status, input_data, output_data, error_info FROM conversation_parts "
                    "WHERE conversation_id = :cid AND tool_name = 'calculator' ORDER BY seq"
                ),
                {"cid": state.cid},
            )
        ).all()
    requested = [row for row in rows if row.part_type == "tool_request"]
    answered = [row for row in rows if row.part_type == "tool_response"]
    # The request rows keep what the model emitted; the lock is applied at execution.
    assert [row.input_data for row in requested] == [_SUPPLIED_LOCKED, _WITHOUT_LOCKED]
    assert [row.status for row in answered] == ["failed", "completed"]
    assert answered[0].output_data["error_type"] == "ToolValidationError"
    assert answered[0].error_info == {
        "error_message": (
            "Tool 'calculator' does not accept 'operator': a workspace admin fixed this argument. "
            "Call the tool again without it."
        )
    }
    assert answered[1].output_data["result"] == "Result: 42"
