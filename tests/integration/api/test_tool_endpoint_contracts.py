"""Tool endpoint contracts through real HTTP, PostgreSQL writes, and the Deno registration check.

Covers the catalog wire shape, workspace availability (an unavailable tool leaves every run and cannot be assigned,
while its assignments persist), assignment overrides set by the optional PUT body, availability-and-approval-only
edits of system tools, archive-on-delete with name reuse, ``agent_ids`` on create (including rollback),
authorize-before-load, draft validation, and the ``ApiError`` body.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.models.agent_models import AgentConfig
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.tenant_external_api_key_service import TenantExternalApiKeyService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

_TOOL_PREFIX = "contract_tool_"
_SUMMARY_FIELDS = {
    "id",
    "name",
    "description",
    "source",
    "kind",
    "available",
    "editable",
    "default_for_new_agent",
    "agents",
    "created_at",
    "updated_at",
    "display_name",
    "group",
    "tags",
    "icon",
    "icon_variant",
    "icon_color",
    "approval_required",
    "approval_timeout",
    "revision",
    "created_by_user_id",
    "mcp_server_id",
    "mcp_server_name",
    "required_for",
    "required_tools",
    "required_skills",
    "required_artifacts",
    "available_during",
    "integration_dependencies",
    "integration_availability",
}
_DETAIL_FIELDS = _SUMMARY_FIELDS | {
    "parameters",
    "parameter_type_hints",
    "examples",
    "animation_type",
    "timeline_source",
    "show_in_timeline",
    "show_in_panel",
    "runtime_visibility",
    "execution_timeout",
    "auth",
    "supports_async",
    "client_dependencies",
    "has_credentials",
}


def _principal(subject: str):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=[],
    )


# The development bypass principal is the tenant admin; any other user is not.
def _admin():
    return _principal("dev|local-dev-user")


def _member():
    return _principal("auth0|tools-member")


def _act_as(principal) -> None:
    app.dependency_overrides[get_current_user] = lambda: principal


async def _delete_contract_rows() -> None:
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            text("DELETE FROM agent_tools WHERE tool_id IN (SELECT id FROM tools WHERE name LIKE :prefix)"),
            {"prefix": f"{_TOOL_PREFIX}%"},
        )
        await session.execute(text("DELETE FROM tools WHERE name LIKE :prefix"), {"prefix": f"{_TOOL_PREFIX}%"})
        await session.commit()


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            _act_as(_admin())
            yield http_client
            await _delete_contract_rows()
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        await close_database()
        set_current_tenant(None)


@pytest.fixture
async def agent(client: AsyncClient) -> AsyncIterator[str]:
    agent_id = str(uuid4())
    db = await get_database()
    await db.create_agent(
        AgentConfig(id=agent_id, name=f"ToolContract{uuid4().hex}", description="Tool contract", is_system_agent=False)
    )
    try:
        yield agent_id
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()


def _draft(name: str, **fields) -> dict:
    return {
        "name": name,
        "description": "Echo the input.",
        "function_code": f"export function {name}(value: string) {{ return {{ value }}; }}",
        "args_schema": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
        "export_name": name,
        **fields,
    }


async def _create(client: AsyncClient, **fields) -> dict:
    created = await client.post("/api/v1/tools", json=_draft(f"{_TOOL_PREFIX}{uuid4().hex[:10]}", **fields))
    assert created.status_code == 201, created.text
    return created.json()


async def _runtime_tool_names(agent_id: str) -> set[str]:
    """The tool names a run of the agent is offered."""
    assignments = await get_active_agent_tool_assignments(await get_database(), [agent_id])
    return set(assignments[agent_id].tool_names)


@pytest.mark.asyncio
async def test_unavailable_tool_leaves_every_run_and_cannot_be_assigned(client: AsyncClient, agent: str) -> None:
    created = await _create(client, agent_ids=[agent])
    assert set(created) == _DETAIL_FIELDS
    assert (created["source"], created["kind"], created["available"], created["editable"]) == (
        "custom",
        "custom",
        True,
        True,
    )
    assert [ref["id"] for ref in created["agents"]] == [agent]
    listed = await client.get("/api/v1/tools", params={"name": created["name"]})
    assert listed.status_code == 200, listed.text
    [summary] = listed.json()
    assert set(summary) == _SUMMARY_FIELDS
    assert created["name"] in await _runtime_tool_names(agent)

    paused = await client.patch(f"/api/v1/tools/{created['id']}", json={"available": False})
    assert paused.status_code == 200, paused.text
    assert paused.json()["available"] is False
    assert (await client.get("/api/v1/tools", params={"name": created["name"]})).json() == []
    [hidden] = (
        await client.get("/api/v1/tools", params={"name": created["name"], "include_unavailable": "true"})
    ).json()
    assert hidden["available"] is False
    assert created["name"] not in await _runtime_tool_names(agent)
    assert created["id"] not in {tool["id"] for tool in (await client.get(f"/api/v1/agents/{agent}/tools")).json()}
    kept = await client.get(f"/api/v1/agents/{agent}/tools", params={"include_unavailable": "true"})
    assert created["id"] in {tool["id"] for tool in kept.json()}

    other_agent_id = str(uuid4())
    refused = await client.put(f"/api/v1/agents/{other_agent_id}/tools/{created['id']}")
    assert refused.status_code == 404
    assert refused.json()["code"] == "agent_not_found"
    refused = await client.put(f"/api/v1/agents/{agent}/tools/{created['id']}")
    assert refused.status_code == 409
    assert refused.json()["code"] == "tool_unavailable"

    restored = await client.patch(f"/api/v1/tools/{created['id']}", json={"available": True})
    assert restored.status_code == 200, restored.text
    assert created["name"] in await _runtime_tool_names(agent)


@pytest.mark.asyncio
async def test_catalog_lists_tools_whose_integration_is_missing_from_one_status_read(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the catalog omits a tool whose integration is unconfigured, reports a requirement the tool does
    not declare, or reads tenant integration state once per listed tool."""
    for env_var in ("OPENWEATHER_API_KEY", "PERPLEXITY_API_KEY", "EXA_API_KEY", "PARALLEL_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "platform-youtube-key")
    status_reads = 0
    load_rows = TenantExternalApiKeyService._load_integration_rows

    async def counted_load_rows(self: TenantExternalApiKeyService, tenant_id: str):
        nonlocal status_reads
        status_reads += 1
        return await load_rows(self, tenant_id)

    monkeypatch.setattr(TenantExternalApiKeyService, "_load_integration_rows", counted_load_rows)

    listed = await client.get("/api/v1/tools", params={"include_unavailable": True})

    assert listed.status_code == 200, listed.text
    assert status_reads == 1
    by_name = {tool["name"]: tool for tool in listed.json()}
    assert by_name["get_current_weather"]["integration_dependencies"] == [
        {"provider_id": "openweather", "required": True, "visibility": "catalog", "capability": "current_weather"}
    ]
    assert by_name["get_current_weather"]["integration_availability"] == {
        "tool_name": "get_current_weather",
        "available": False,
        "missing_required_provider_ids": ["openweather"],
        "dependencies": [
            {
                "provider_id": "openweather",
                "required": True,
                "visibility": "catalog",
                "configured": False,
                "available": False,
                "source": "none",
                "missing_fields": [],
                "missing_capabilities": ["current_weather"],
                "fields": [],
                "capability": "current_weather",
                "reason_code": None,
                "reason": "OpenWeather integration is not configured.",
            }
        ],
    }
    assert by_name["search_web"]["integration_availability"]["dependencies"] == [
        {
            "provider_id": None,
            "required": True,
            "visibility": "catalog",
            "configured": False,
            "available": False,
            "source": "none",
            "missing_fields": [],
            "missing_capabilities": ["web_search"],
            "fields": [],
            "capability": "web_search",
            "reason_code": None,
            "reason": "No web_search integration is configured.",
        }
    ]
    youtube = by_name["search_youtube_videos"]["integration_availability"]
    assert (youtube["available"], youtube["dependencies"][0]["source"]) == (True, "platform")
    assert (
        by_name["get_url_context"]["integration_dependencies"],
        by_name["get_url_context"]["integration_availability"],
    ) == ([], None)

    detail = await client.get(f"/api/v1/tools/{by_name['get_current_weather']['id']}")
    assert detail.status_code == 200, detail.text
    assert {key: detail.json()[key] for key in ("integration_dependencies", "integration_availability")} == {
        key: by_name["get_current_weather"][key] for key in ("integration_dependencies", "integration_availability")
    }


@pytest.mark.asyncio
async def test_assignment_body_sets_overrides_and_bodyless_put_keeps_them(client: AsyncClient, agent: str) -> None:
    created = await _create(client)
    path = f"/api/v1/agents/{agent}/tools/{created['id']}"

    assigned = await client.put(path, json={"approval_required": True, "approval_timeout": 120})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assignment"] == {
        "approval_required": True,
        "approval_timeout": 120,
        "execution_timeout": None,
        "automatically_attached": False,
        "required_by": [],
    }
    reasserted = await client.put(path)
    assert reasserted.status_code == 200, reasserted.text
    assert reasserted.json()["assignment"]["approval_required"] is True
    cleared = await client.put(path, json={})
    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["assignment"]["approval_required"], cleared.json()["assignment"]["approval_timeout"]) == (
        None,
        None,
    )
    invalid = await client.put(path, json={"approval_timeout": 30})
    assert invalid.status_code == 422

    assert (await client.delete(path)).status_code == 204
    assert (await client.delete(path)).status_code == 204
    assert created["id"] not in {tool["id"] for tool in (await client.get(f"/api/v1/agents/{agent}/tools")).json()}
    assert created["name"] not in await _runtime_tool_names(agent)


@pytest.mark.asyncio
async def test_system_tool_accepts_only_availability_and_approval(client: AsyncClient) -> None:
    listed = await client.get("/api/v1/tools")
    assert listed.status_code == 200, listed.text
    system_tool = next(
        tool for tool in listed.json() if tool["kind"] == "system" and not tool["required_for"] and not tool["agents"]
    )
    path = f"/api/v1/tools/{system_tool['id']}"

    refused = await client.patch(path, json={"description": "Rewritten"})
    assert refused.status_code == 409
    assert refused.json()["code"] == "tool_not_editable"
    assert (await client.delete(path)).json()["code"] == "tool_not_deletable"

    approved = await client.patch(path, json={"approval_required": True, "approval_timeout": 60})
    assert approved.status_code == 200, approved.text
    assert (approved.json()["approval_required"], approved.json()["approval_timeout"]) == (True, 60)
    try:
        paused = await client.patch(path, json={"available": False})
        assert paused.status_code == 200, paused.text
        assert paused.json()["available"] is False
    finally:
        assert (
            await client.patch(path, json={"available": True, "approval_required": system_tool["approval_required"]})
        ).status_code == 200


@pytest.mark.asyncio
async def test_delete_archives_an_unassigned_custom_tool_and_frees_its_name(client: AsyncClient, agent: str) -> None:
    created = await _create(client, agent_ids=[agent])
    refused = await client.delete(f"/api/v1/tools/{created['id']}")
    assert refused.status_code == 409
    assert refused.json() == {
        "code": "tool_assigned",
        "message": (
            f"Tool '{created['name']}' is assigned to 1 agent(s); unassign it from every agent before deleting."
        ),
        "details": {"agent_count": 1},
    }
    assert (await client.delete(f"/api/v1/agents/{agent}/tools/{created['id']}")).status_code == 204

    assert (await client.delete(f"/api/v1/tools/{created['id']}")).status_code == 204
    missing = await client.get(f"/api/v1/tools/{created['id']}")
    assert missing.status_code == 404
    assert missing.json()["code"] == "tool_not_found"
    async with (await get_database()).async_session_factory() as session:
        archived_at = await session.scalar(
            text("SELECT archived_at FROM tools WHERE id = CAST(:id AS uuid)"), {"id": created["id"]}
        )
    assert archived_at is not None

    recreated = await client.post("/api/v1/tools", json=_draft(created["name"]))
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] == created["id"]
    assert recreated.json()["available"] is True


@pytest.mark.asyncio
async def test_create_with_unknown_agent_writes_nothing(client: AsyncClient) -> None:
    name = f"{_TOOL_PREFIX}{uuid4().hex[:10]}"
    missing_agent = str(uuid4())
    response = await client.post("/api/v1/tools", json=_draft(name, agent_ids=[missing_agent]))
    assert response.status_code == 404
    assert response.json() == {
        "code": "agent_not_found",
        "message": f"Agents not found: {missing_agent}.",
        "details": {"agent_ids": [missing_agent]},
    }
    async with (await get_database()).async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM tools WHERE name = :name"), {"name": name}) == 0


@pytest.mark.asyncio
async def test_non_admin_is_refused_before_the_tool_is_loaded(client: AsyncClient) -> None:
    _act_as(_member())
    unknown = uuid4()
    for response in (
        await client.get(f"/api/v1/tools/{unknown}"),
        await client.patch(f"/api/v1/tools/{unknown}", json={"available": False}),
        await client.get("/api/v1/tools"),
    ):
        assert response.status_code == 403
        assert response.json() == {
            "code": "permission_denied",
            "message": "Tenant admin permission required for tool changes.",
            "details": None,
        }


@pytest.mark.asyncio
async def test_validate_reports_draft_problems_without_saving(client: AsyncClient) -> None:
    name = f"{_TOOL_PREFIX}{uuid4().hex[:10]}"
    valid = await client.post("/api/v1/tools/validate", json=_draft(name))
    assert valid.status_code == 200, valid.text
    assert valid.json() == {"valid": True, "errors": [], "sandbox_unavailable": False, "message": None}

    invalid = await client.post("/api/v1/tools/validate", json=_draft(name, export_name="other_name"))
    assert invalid.status_code == 200, invalid.text
    assert invalid.json()["valid"] is False
    assert [error["field"] for error in invalid.json()["errors"]] == ["export_name"]
    async with (await get_database()).async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM tools WHERE name = :name"), {"name": name}) == 0


def _admin_machine(*scopes: str):
    return authenticated_principal_fixture(
        user_id="tools-contract-client@clients",
        email=None,
        tenant_name=os.environ["TENANT"],
        principal_type="machine",
        token_scopes=["agentflow:admin", *scopes],
    )


@pytest.mark.asyncio
async def test_admin_machine_needs_the_tool_scope_for_each_kind_of_write(client: AsyncClient) -> None:
    created = await _create(client)
    path = f"/api/v1/tools/{created['id']}"

    _act_as(_admin_machine())
    assert (await client.patch(path, json={"available": False})).json()["code"] == "permission_denied"
    _act_as(_admin_machine("tools:write"))
    assert (await client.patch(path, json={"approval_required": True})).json()["code"] == "permission_denied"
    paused = await client.patch(path, json={"available": False})
    assert paused.status_code == 200, paused.text
    _act_as(_admin_machine("tools:approve-config"))
    approved = await client.patch(path, json={"approval_required": True})
    assert approved.status_code == 200, approved.text
    assert approved.json()["approval_required"] is True


@pytest.mark.asyncio
async def test_stats_of_a_tool_without_approvals_are_zero(client: AsyncClient) -> None:
    created = await _create(client)
    stats = await client.get(f"/api/v1/tools/{created['id']}/stats")
    assert stats.status_code == 200, stats.text
    assert stats.json() == {
        "tool_id": created["id"],
        "total_requests": 0,
        "approved_count": 0,
        "denied_count": 0,
        "timeout_count": 0,
        "cancelled_count": 0,
        "orphaned_count": 0,
        "success_rate": 0.0,
        "avg_response_time": 0.0,
    }
    assert (await client.get(f"/api/v1/tools/{uuid4()}/stats")).json()["code"] == "tool_not_found"
