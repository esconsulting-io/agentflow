"""Tool endpoint contracts through real HTTP, PostgreSQL writes, and the SugarBun registration check.

Covers the catalog wire shape, workspace availability (an unavailable tool leaves every run and cannot be assigned,
while its assignments persist), assignment overrides set by the optional PUT body, availability-and-approval-only
edits of system tools, archive-on-delete with name reuse, ``agent_ids`` on create (including rollback),
authorize-before-load, draft validation, and the ``ApiError`` body.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
from unittest.mock import AsyncMock
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.app.asgi import app
from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.integrations import availability as integration_availability
from agentflow_core.llm.model_registry import (
    get_model_provider,
    get_supported_model_ids,
    supports_json_schema_response_format,
)
from agentflow_core.llm.reasoning import background_reasoning_for_model
from agentflow_core.llm.tenant_resolution import chat_model_waterfall, resolve_tenant_model
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService, get_tenant_llm_service
from tests.fixtures.argument_lock_probes import argument_lock_probes  # noqa: F401 - registers the probe tools
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import use_platform_provider_keys

pytestmark = [pytest.mark.integration, pytest.mark.database]

_TOOL_PREFIX = "contract_tool_"
_SUMMARY_FIELDS = {
    "id",
    "name",
    "description",
    "source",
    "kind",
    "available",
    "is_public",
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
    "required_when",
    "required_tools",
    "required_skills",
    "required_artifacts",
    "available_during",
    "integration_dependencies",
    "integration_availability",
    "locked_arguments",
    "bound_arguments",
    "lockable_arguments",
    "runtime_issue",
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
}


def _principal(subject: str, *, scopes: tuple[str, ...] = ()):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=list(scopes),
    )


# A tenant admin holds the signed admin scope; any other user is not an admin.
def _admin():
    return _principal("auth0|tenant-admin", scopes=("agentflow:admin",))


def _member():
    return _principal("auth0|tools-member")


async def _delete_contract_rows() -> None:
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            text("DELETE FROM agent_tools WHERE tool_id IN (SELECT id FROM tools WHERE name LIKE :prefix)"),
            {"prefix": f"{_TOOL_PREFIX}%"},
        )
        await session.execute(text("DELETE FROM tools WHERE name LIKE :prefix"), {"prefix": f"{_TOOL_PREFIX}%"})
        await session.commit()


@pytest.fixture
async def tool_contract_client(act_as) -> AsyncIterator[AsyncClient]:
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            act_as(_admin())
            yield http_client
            await _delete_contract_rows()
    finally:
        await close_database()
        set_current_tenant(None)


@pytest.fixture
async def tool_contract_agent(tool_contract_client: AsyncClient) -> AsyncIterator[str]:
    agent_id = str(uuid4())
    db = await get_database()
    await AgentCatalogStore(db).create_agent(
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


async def _create(tool_contract_client: AsyncClient, **fields) -> dict:
    created = await tool_contract_client.post(
        "/api/v1/tools", json=_draft(f"{_TOOL_PREFIX}{uuid4().hex[:10]}", **fields)
    )
    assert created.status_code == 201, created.text
    return created.json()


async def _runtime_tool_names(agent_id: str) -> set[str]:
    """The tool names a run of the agent is offered."""
    assignments = await get_active_agent_tool_assignments(await get_database(), [agent_id])
    return set(assignments[agent_id].tool_names)


async def test_unavailable_tool_leaves_every_run_and_cannot_be_assigned(
    tool_contract_client: AsyncClient, tool_contract_agent: str
) -> None:
    created = await _create(tool_contract_client, agent_ids=[tool_contract_agent])
    assert set(created) == _DETAIL_FIELDS
    assert (created["source"], created["kind"], created["available"], created["editable"]) == (
        "custom",
        "custom",
        True,
        True,
    )
    assert [ref["id"] for ref in created["agents"]] == [tool_contract_agent]
    listed = await tool_contract_client.get("/api/v1/tools", params={"name": created["name"]})
    assert listed.status_code == 200, listed.text
    [summary] = listed.json()
    assert set(summary) == _SUMMARY_FIELDS
    assert created["name"] in await _runtime_tool_names(tool_contract_agent)

    paused = await tool_contract_client.patch(f"/api/v1/tools/{created['id']}", json={"available": False})
    assert paused.status_code == 200, paused.text
    assert paused.json()["available"] is False
    assert (await tool_contract_client.get("/api/v1/tools", params={"name": created["name"]})).json() == []
    [hidden] = (
        await tool_contract_client.get("/api/v1/tools", params={"name": created["name"], "include_unavailable": "true"})
    ).json()
    assert hidden["available"] is False
    assert created["name"] not in await _runtime_tool_names(tool_contract_agent)
    assert created["id"] not in {
        tool["id"] for tool in (await tool_contract_client.get(f"/api/v1/agents/{tool_contract_agent}/tools")).json()
    }
    kept = await tool_contract_client.get(
        f"/api/v1/agents/{tool_contract_agent}/tools", params={"include_unavailable": "true"}
    )
    assert created["id"] in {tool["id"] for tool in kept.json()}

    other_agent_id = str(uuid4())
    refused = await tool_contract_client.put(f"/api/v1/agents/{other_agent_id}/tools/{created['id']}")
    assert refused.status_code == 404
    assert refused.json()["code"] == "agent_not_found"
    refused = await tool_contract_client.put(f"/api/v1/agents/{tool_contract_agent}/tools/{created['id']}")
    assert refused.status_code == 409
    assert refused.json()["code"] == "tool_unavailable"

    restored = await tool_contract_client.patch(f"/api/v1/tools/{created['id']}", json={"available": True})
    assert restored.status_code == 200, restored.text
    assert created["name"] in await _runtime_tool_names(tool_contract_agent)


async def test_catalog_lists_tools_whose_integration_is_missing_from_one_status_read(
    tool_contract_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the catalog omits a tool whose integration is unconfigured, reports a requirement the tool does
    not declare or without its integration's display name, or reads tenant integration state once per listed tool."""
    for env_var in ("GOOGLE_API_KEY", "PERPLEXITY_API_KEY", "EXA_API_KEY", "PARALLEL_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)
    status_reads = 0
    load_statuses = integration_availability.list_integration_statuses

    async def counted_load_statuses(session):
        nonlocal status_reads
        status_reads += 1
        return await load_statuses(session)

    monkeypatch.setattr(integration_availability, "list_integration_statuses", counted_load_statuses)

    listed = await tool_contract_client.get("/api/v1/tools", params={"include_unavailable": True})

    assert listed.status_code == 200, listed.text
    assert status_reads == 1
    by_name = {tool["name"]: tool for tool in listed.json()}
    assert by_name["search_youtube_videos"]["integration_dependencies"] == [
        {"provider_id": "youtube", "required": True, "visibility": "catalog", "capability": "video_search"}
    ]
    assert by_name["search_youtube_videos"]["integration_availability"] == {
        "tool_name": "search_youtube_videos",
        "available": False,
        "missing_required_provider_ids": ["youtube"],
        "dependencies": [
            {
                "provider_id": "youtube",
                "display_name": "YouTube Data API",
                "required": True,
                "visibility": "catalog",
                "configured": False,
                "available": False,
                "source": "none",
                "missing_fields": [],
                "missing_capabilities": ["video_search"],
                "fields": [],
                "capability": "video_search",
                "reason_code": None,
                "reason": "YouTube Data API integration is not configured.",
            }
        ],
    }
    assert by_name["search_web"]["integration_availability"]["dependencies"] == [
        {
            "provider_id": None,
            "display_name": None,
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
    assert (
        by_name["get_url_context"]["integration_dependencies"],
        by_name["get_url_context"]["integration_availability"],
    ) == ([], None)

    detail = await tool_contract_client.get(f"/api/v1/tools/{by_name['search_youtube_videos']['id']}")
    assert detail.status_code == 200, detail.text
    assert {key: detail.json()[key] for key in ("integration_dependencies", "integration_availability")} == {
        key: by_name["search_youtube_videos"][key] for key in ("integration_dependencies", "integration_availability")
    }


async def test_assignment_body_sets_overrides_and_bodyless_put_keeps_them(
    tool_contract_client: AsyncClient, tool_contract_agent: str
) -> None:
    created = await _create(tool_contract_client)
    path = f"/api/v1/agents/{tool_contract_agent}/tools/{created['id']}"

    assigned = await tool_contract_client.put(path, json={"approval_required": True, "approval_timeout": 120})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assignment"] == {
        "approval_required": True,
        "approval_timeout": 120,
        "execution_timeout": None,
        "automatically_attached": False,
        "required_by": [],
    }
    reasserted = await tool_contract_client.put(path)
    assert reasserted.status_code == 200, reasserted.text
    assert reasserted.json()["assignment"]["approval_required"] is True
    cleared = await tool_contract_client.put(path, json={})
    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["assignment"]["approval_required"], cleared.json()["assignment"]["approval_timeout"]) == (
        None,
        None,
    )
    invalid = await tool_contract_client.put(path, json={"approval_timeout": 30})
    assert invalid.status_code == 422

    assert (await tool_contract_client.delete(path)).status_code == 204
    assert (await tool_contract_client.delete(path)).status_code == 204
    assert created["id"] not in {
        tool["id"] for tool in (await tool_contract_client.get(f"/api/v1/agents/{tool_contract_agent}/tools")).json()
    }
    assert created["name"] not in await _runtime_tool_names(tool_contract_agent)


async def test_catalog_exposes_draft_requirements_independently_of_display_labels(
    tool_contract_client: AsyncClient,
) -> None:
    response = await tool_contract_client.get("/api/v1/tools")
    assert response.status_code == 200
    conditions = {tool["name"]: set(tool["required_when"]) for tool in response.json()}
    assert conditions["get_cached_result"] == {"baseline"}
    assert conditions["message_agent"] == {"sub_agents", "parent_agents"}
    assert conditions["load_skill"] == {"skills"}
    assert conditions["read_artifact"] == conditions["update_artifact"] == {"authored_artifacts"}
    assert conditions["calculator"] == set()


async def test_system_tool_accepts_only_availability_and_approval(tool_contract_client: AsyncClient) -> None:
    listed = await tool_contract_client.get("/api/v1/tools")
    assert listed.status_code == 200, listed.text
    system_tool = next(
        tool for tool in listed.json() if tool["kind"] == "system" and not tool["required_for"] and not tool["agents"]
    )
    path = f"/api/v1/tools/{system_tool['id']}"

    refused = await tool_contract_client.patch(path, json={"description": "Rewritten"})
    assert refused.status_code == 409
    assert refused.json()["code"] == "tool_not_editable"
    assert (await tool_contract_client.delete(path)).json()["code"] == "tool_not_deletable"

    approved = await tool_contract_client.patch(path, json={"approval_required": True, "approval_timeout": 60})
    assert approved.status_code == 200, approved.text
    assert (approved.json()["approval_required"], approved.json()["approval_timeout"]) == (True, 60)
    try:
        paused = await tool_contract_client.patch(path, json={"available": False})
        assert paused.status_code == 200, paused.text
        assert paused.json()["available"] is False
    finally:
        assert (
            await tool_contract_client.patch(
                path, json={"available": True, "approval_required": system_tool["approval_required"]}
            )
        ).status_code == 200


async def _system_tool(tool_contract_client: AsyncClient, name: str) -> dict:
    listed = await tool_contract_client.get("/api/v1/tools", params={"name": name, "include_unavailable": "true"})
    assert listed.status_code == 200, listed.text
    [tool] = listed.json()
    return tool


@pytest.mark.usefixtures("argument_lock_probes")
async def test_argument_locks_are_validated_replaced_and_reported_with_resolved_defaults(
    act_as, tool_contract_client: AsyncClient, tool_contract_agent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an invalid lock or a lock on a model the workspace has not enabled is saved, a save does not
    replace the whole map, a system-tool sync drops a lock,
    a lockable argument reports a default other than the value a run would use, or a reader who is not a tool admin
    receives the locked values."""
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    tenant = os.environ["TENANT"]
    default_model = (
        await resolve_tenant_model(tenant, None, task="argument lock probe", require_json_schema=True)
    ).model
    policy = await get_tenant_llm_service().get_model_policy(tenant)
    other_model = chat_model_waterfall(policy, (), require_json_schema=True)[-1]
    assert other_model != default_model
    efforts = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]

    def effort_default(model: str) -> str | None:
        reasoning = background_reasoning_for_model(model)
        return reasoning.effort if reasoning.mode == "effort" else "none" if reasoning.mode == "disabled" else None

    await create_tenant_tool_state().sync_system_tools_to_db(await get_database())
    probe = await _system_tool(tool_contract_client, "argument_lock_probe")
    assert probe["locked_arguments"] == {}
    assert probe["lockable_arguments"] == [
        {"name": "model", "kind": "chat_model", "options": None, "nullable": True, "resolved_default": default_model},
        {
            "name": "reasoning_effort",
            "kind": "enum",
            "options": efforts,
            "nullable": True,
            "resolved_default": effort_default(default_model),
        },
        {
            "name": "aspect_ratio",
            "kind": "enum",
            "options": ["16:9", "1:1", "9:16"],
            "nullable": False,
            "resolved_default": "16:9",
        },
    ]
    assert (await _system_tool(tool_contract_client, "calculator"))["lockable_arguments"] == []
    path = f"/api/v1/tools/{probe['id']}"
    custom = await _create(tool_contract_client)
    image = await _system_tool(tool_contract_client, "generate_image")
    # Valid for the argument's type, but its provider has no platform key here, so the workspace has not enabled it.
    not_enabled_chat_model = next(
        model
        for model in get_supported_model_ids()
        if supports_json_schema_response_format(model) and get_model_provider(model, default=None) == "xai"
    )
    assert not policy.is_model_enabled(not_enabled_chat_model)
    assert not policy.is_model_enabled("gemini/gemini-3.1-flash-image")

    for target, locked_arguments, reason in [
        (path, {"palette": "dark"}, "Tool 'argument_lock_probe' has no argument 'palette'"),
        (path, {"blocking": False}, "Argument 'blocking' of tool 'argument_lock_probe' is reserved"),
        (path, {"runtime": {}}, "Argument 'runtime' of tool 'argument_lock_probe' is reserved"),
        (path, {"model": "not-a-model"}, "Locked value for argument 'model' of tool 'argument_lock_probe' is invalid"),
        (path, {"reasoning_effort": "huge"}, "Locked value for argument 'reasoning_effort'"),
        (
            path,
            {"aspect_ratio": None},
            "Locked value for argument 'aspect_ratio' of tool 'argument_lock_probe' is invalid",
        ),
        (
            f"/api/v1/tools/{custom['id']}",
            {"value": 5},
            f"Locked value for argument 'value' of tool '{custom['name']}' is invalid",
        ),
        (
            path,
            {"model": not_enabled_chat_model},
            f"Locked value for argument 'model' of tool 'argument_lock_probe' is invalid: model "
            f"'{not_enabled_chat_model}' is not enabled in this workspace",
        ),
        (
            f"/api/v1/tools/{image['id']}",
            {"model": "gemini/gemini-3.1-flash-image"},
            "Locked value for argument 'model' of tool 'generate_image' is invalid: model "
            "'gemini/gemini-3.1-flash-image' is not enabled in this workspace",
        ),
    ]:
        refused = await tool_contract_client.patch(target, json={"locked_arguments": locked_arguments})
        assert refused.status_code == 422, refused.text
        assert refused.json()["code"] == "tool_invalid"
        assert refused.json()["message"].startswith(reason)
    assert (await tool_contract_client.patch(path, json={"locked_arguments": None})).status_code == 422
    assert (await _system_tool(tool_contract_client, "argument_lock_probe"))["locked_arguments"] == {}

    try:
        locked = await tool_contract_client.patch(
            path, json={"locked_arguments": {"model": other_model, "reasoning_effort": "high"}}
        )
        assert locked.status_code == 200, locked.text
        assert locked.json()["locked_arguments"] == {"model": other_model, "reasoning_effort": "high"}
        # The effort default follows the model that will run, which is now the locked one.
        assert [entry["resolved_default"] for entry in locked.json()["lockable_arguments"]] == [
            default_model,
            effort_default(other_model),
            "16:9",
        ]
        await create_tenant_tool_state().sync_system_tools_to_db(await get_database())
        assert (await _system_tool(tool_contract_client, "argument_lock_probe"))["locked_arguments"] == {
            "model": other_model,
            "reasoning_effort": "high",
        }

        assigned = await tool_contract_client.put(f"/api/v1/agents/{tool_contract_agent}/tools/{probe['id']}")
        assert assigned.status_code == 200, assigned.text
        assert assigned.json()["locked_arguments"] == {"model": other_model, "reasoning_effort": "high"}
        act_as(_member())
        as_member = await tool_contract_client.get(f"/api/v1/agents/{tool_contract_agent}/tools")
        act_as(_admin())
        assert as_member.status_code == 200, as_member.text
        [member_view] = [tool for tool in as_member.json() if tool["id"] == probe["id"]]
        assert (member_view["locked_arguments"], member_view["lockable_arguments"]) == ({}, [])

        replaced = await tool_contract_client.patch(path, json={"locked_arguments": {"model": None}})
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["locked_arguments"] == {"model": None}
        assert (await tool_contract_client.get(path)).json()["locked_arguments"] == {"model": None}
    finally:
        cleared = await tool_contract_client.patch(path, json={"locked_arguments": {}})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["locked_arguments"] == {}

    act_as(_member())
    assert (await tool_contract_client.patch(path, json={"locked_arguments": {"model": None}})).status_code == 403


async def test_catalog_resolves_lockable_defaults_from_one_model_policy_read(
    tool_contract_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when listing the catalog reads the tenant model policy once per tool instead of once per request."""
    policy_reads = 0
    read_policy = TenantLLMService.get_model_policy

    async def counted_read_policy(self: TenantLLMService, tenant_id: str, **kwargs):
        nonlocal policy_reads
        policy_reads += 1
        return await read_policy(self, tenant_id, **kwargs)

    monkeypatch.setattr(TenantLLMService, "get_model_policy", counted_read_policy)

    listed = await tool_contract_client.get("/api/v1/tools", params={"include_unavailable": True})

    assert listed.status_code == 200, listed.text
    assert sum(1 for tool in listed.json() if tool["lockable_arguments"]) >= 2
    assert policy_reads == 1


async def test_delete_archives_an_unassigned_custom_tool_and_frees_its_name(
    act_as, tool_contract_client: AsyncClient, tool_contract_agent: str
) -> None:
    creator = _member()
    elevated = creator.model_copy(update={"token_scopes": ("agentflow:admin",)})
    act_as(elevated)
    created = await _create(tool_contract_client, agent_ids=[tool_contract_agent])
    refused = await tool_contract_client.delete(f"/api/v1/tools/{created['id']}")
    assert refused.status_code == 409
    assert refused.json() == {
        "request_id": refused.headers["X-Request-ID"],
        "code": "tool_assigned",
        "message": (
            f"Tool '{created['name']}' is assigned to 1 agent(s); unassign it from every agent before deleting."
        ),
        "details": {"agent_count": 1},
        "detail": {
            "code": "tool_assigned",
            "error_code": "tool_assigned",
            "message": refused.json()["message"],
            "agent_count": 1,
        },
    }
    assert (
        await tool_contract_client.delete(f"/api/v1/agents/{tool_contract_agent}/tools/{created['id']}")
    ).status_code == 204

    # An admin's tool is shared with the workspace, so only a tenant admin deletes it, even its creator once demoted.
    for member in (_principal("auth0|tools-other-member"), creator):
        act_as(member)
        denied = await tool_contract_client.delete(f"/api/v1/tools/{created['id']}")
        assert (denied.status_code, denied.json()["message"]) == (
            403,
            "Only a tenant admin can change a tool shared with the workspace; its creator changes it only while it is "
            "private.",
        )

    act_as(elevated)
    assert (await tool_contract_client.delete(f"/api/v1/tools/{created['id']}")).status_code == 204
    missing = await tool_contract_client.get(f"/api/v1/tools/{created['id']}")
    assert missing.status_code == 404
    assert missing.json()["code"] == "tool_not_found"
    async with (await get_database()).async_session_factory() as session:
        archived_at = await session.scalar(
            text("SELECT archived_at FROM tools WHERE id = CAST(:id AS uuid)"), {"id": created["id"]}
        )
    assert archived_at is not None

    recreated = await tool_contract_client.post("/api/v1/tools", json=_draft(created["name"]))
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] == created["id"]
    assert recreated.json()["available"] is True


async def test_export_keeps_tool_source_and_approval_without_transferring_grants(
    act_as, tool_contract_client: AsyncClient, tool_contract_agent
) -> None:
    original = await _create(tool_contract_client, agent_ids=[tool_contract_agent], approval_required=True)
    route = f"/api/v1/tools/{original['id']}/export"
    act_as(_member())
    denied = await tool_contract_client.get(route)
    assert denied.status_code == 403, denied.text
    act_as(_admin())
    exported = await tool_contract_client.get(route)
    assert exported.status_code == 200, exported.text
    document = exported.json()
    assert document["function_code"] == _draft(original["name"])["function_code"]
    assert document["approval_required"] is True
    assert not {"agent_ids", "id", "created_by_user_id", "permission_review_fingerprint"} & document.keys()
    # A same-tenant copy needs a new name and a matching JavaScript export.
    copy_name = f"{_TOOL_PREFIX}{uuid4().hex[:10]}"
    document.update(name=copy_name, export_name=copy_name, function_code=_draft(copy_name)["function_code"])
    copied = await tool_contract_client.post("/api/v1/tools", json=document)
    assert copied.status_code == 201, copied.text
    assert copied.json()["agents"] == []
    readback = await tool_contract_client.get(f"/api/v1/tools/{copied.json()['id']}/export")
    assert readback.json() == document


async def test_create_with_unknown_agent_writes_nothing(tool_contract_client: AsyncClient) -> None:
    name = f"{_TOOL_PREFIX}{uuid4().hex[:10]}"
    missing_agent = str(uuid4())
    response = await tool_contract_client.post("/api/v1/tools", json=_draft(name, agent_ids=[missing_agent]))
    assert response.status_code == 404
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "agent_not_found",
        "message": f"Agents not found: {missing_agent}.",
        "details": {"agent_ids": [missing_agent]},
        "detail": {
            "code": "agent_not_found",
            "error_code": "agent_not_found",
            "message": f"Agents not found: {missing_agent}.",
            "agent_ids": [missing_agent],
        },
    }
    async with (await get_database()).async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM tools WHERE name = :name"), {"name": name}) == 0


async def test_non_admin_is_refused_tool_administration_before_the_tool_is_loaded(
    act_as, tool_contract_client: AsyncClient, tool_contract_agent: str
) -> None:
    act_as(_member())
    unknown = uuid4()
    for response in (
        await tool_contract_client.patch(f"/api/v1/tools/{unknown}", json={"available": False}),
        await tool_contract_client.patch(f"/api/v1/tools/{unknown}", json={"is_public": True}),
        await tool_contract_client.get("/api/v1/tools", params={"include_unavailable": True}),
        await tool_contract_client.get(
            f"/api/v1/agents/{tool_contract_agent}/tools", params={"include_unavailable": True}
        ),
    ):
        assert response.status_code == 403
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": "tool_access_denied",
            "message": "Tenant admin permission required to access tool configuration.",
            "details": None,
            "detail": "Tenant admin permission required to access tool configuration.",
        }
    missing = await tool_contract_client.get(f"/api/v1/tools/{unknown}")
    assert (missing.status_code, missing.json()["code"]) == (404, "tool_not_found")
    # Ordinary assignment reads remain available without granting access to hidden configuration.
    visible = await tool_contract_client.get(f"/api/v1/agents/{tool_contract_agent}/tools")
    assert visible.status_code == 200, visible.text
    assert visible.json() == []


async def test_validate_reports_draft_problems_without_saving(tool_contract_client: AsyncClient) -> None:
    name = f"{_TOOL_PREFIX}{uuid4().hex[:10]}"
    valid = await tool_contract_client.post("/api/v1/tools/validate", json=_draft(name))
    assert valid.status_code == 200, valid.text
    result = valid.json()
    permissions = result.pop("permissions")
    fingerprint = permissions.pop("fingerprint")
    assert len(fingerprint) == 64 and all(character in "0123456789abcdef" for character in fingerprint)
    assert permissions == {
        "network_hosts": [],
        "integrations": [],
        "parameters": ["value"],
        "execution_timeout": 300.0,
        "approval_required": False,
    }
    assert result == {"valid": True, "errors": [], "sandbox_unavailable": False, "message": None}

    inferred = _draft(f"{name}_inferred")
    del inferred["args_schema"]
    del inferred["export_name"]
    saved_inferred = await tool_contract_client.post("/api/v1/tools", json=inferred)
    assert saved_inferred.status_code == 201, saved_inferred.text
    inferred_preview = await tool_contract_client.post("/api/v1/tools/validate", json=inferred)
    assert inferred_preview.status_code == 200, inferred_preview.text
    assert inferred_preview.json()["valid"] is True, inferred_preview.text
    assert inferred_preview.json()["permissions"]["parameters"] == ["value"]

    invalid = await tool_contract_client.post("/api/v1/tools/validate", json=_draft(name, export_name="other_name"))
    assert invalid.status_code == 200, invalid.text
    assert invalid.json()["valid"] is False
    assert [error["field"] for error in invalid.json()["errors"]] == ["export_name"]
    async with (await get_database()).async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM tools WHERE name = :name"), {"name": name}) == 0


async def test_tool_creation_reports_author_error_and_rolls_back_internal_failure(
    tool_contract_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = f"{_TOOL_PREFIX}{uuid4().hex[:10]}"
    invalid = _draft(name, auth="user", supports_async=True)
    preview = await tool_contract_client.post("/api/v1/tools/validate", json=invalid)
    assert preview.json()["errors"][0]["field"] == "auth"
    refusal = await tool_contract_client.post("/api/v1/tools", json=invalid)
    assert (refusal.status_code, refusal.json()["code"]) == (422, "tool_invalid")

    monkeypatch.setattr("agentflow_core.app.asgi.local_development_features_enabled", lambda: False)
    existing = await _create(tool_contract_client)
    failure = "catalog audit serialization failed"
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.tools.record_catalog_mutation", AsyncMock(side_effect=TypeError(failure))
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as transport:
        response = await transport.post("/api/v1/tools", json=_draft(name))
        patched = await transport.patch(f"/api/v1/tools/{existing['id']}", json={"available": False})
    assert response.status_code == patched.status_code == 500
    assert failure not in response.text and failure not in patched.text
    assert (await tool_contract_client.get(f"/api/v1/tools/{existing['id']}")).json()["available"] is True
    async with (await get_database()).async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM tools WHERE name=:name"), {"name": name}) == 0


def _admin_machine(*scopes: str):
    return authenticated_principal_fixture(
        user_id="tools-contract-client@clients",
        email=None,
        tenant_name=os.environ["TENANT"],
        principal_type="machine",
        token_scopes=["agentflow:admin", *scopes],
    )


async def test_admin_machine_needs_the_tool_scope_for_each_kind_of_write(
    act_as, tool_contract_client: AsyncClient
) -> None:
    created = await _create(tool_contract_client)
    path = f"/api/v1/tools/{created['id']}"

    act_as(_admin_machine())
    assert (await tool_contract_client.patch(path, json={"available": False})).json()["code"] == "tool_access_denied"
    act_as(_admin_machine("tools:write"))
    assert (await tool_contract_client.patch(path, json={"approval_required": True})).json()[
        "code"
    ] == "tool_access_denied"
    paused = await tool_contract_client.patch(path, json={"available": False})
    assert paused.status_code == 200, paused.text
    act_as(_admin_machine("tools:approve-config"))
    approved = await tool_contract_client.patch(path, json={"approval_required": True})
    assert approved.status_code == 200, approved.text
    assert approved.json()["approval_required"] is True


async def test_stats_of_a_tool_without_approvals_are_zero(tool_contract_client: AsyncClient) -> None:
    created = await _create(tool_contract_client)
    stats = await tool_contract_client.get(f"/api/v1/tools/{created['id']}/stats")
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
    assert (await tool_contract_client.get(f"/api/v1/tools/{uuid4()}/stats")).json()["code"] == "tool_not_found"
