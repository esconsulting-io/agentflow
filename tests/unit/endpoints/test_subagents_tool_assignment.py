from types import SimpleNamespace
import uuid

from fastapi import HTTPException, status
import pytest

from app.endpoints import subagents
from framework.models.enums import ExecutionType
from framework.services.subagent_service import InvalidToolAssignmentsError


@pytest.mark.asyncio
async def test_assign_tool_to_subagent_rejects_sub_agent_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_admin_check(_current_user):
        return None

    class ParentToolManager:
        def get_tool_by_id(self, _tool_id: str):
            return SimpleNamespace(id=str(uuid.uuid4()), name="NestedSubAgent", role=ExecutionType.SUB_AGENT)

    class SubAgentToolManager:
        def has_tool_id(self, _tool_id: str) -> bool:
            raise AssertionError("sub-agent entries must be rejected before assignment checks")

    fake_parent = SimpleNamespace(tool_manager=ParentToolManager())
    fake_sub_agent = SimpleNamespace(tool_manager=SubAgentToolManager())

    async def fake_lookup(_parent_id: str, _subagent_id: str):
        return fake_parent, fake_sub_agent

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents, "_get_parent_and_runtime_sub_agent", fake_lookup)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.assign_tool_to_subagent(
            subagents.ToolAssignmentRequest(tool_identifier=str(uuid.uuid4())),
            id=str(uuid.uuid4()),
            subagent_id=str(uuid.uuid4()),
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == "Only tools can be assigned through this endpoint"


@pytest.mark.asyncio
async def test_create_subagent_returns_422_for_unknown_tool_names(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_admin_check(_current_user):
        return None

    async def reject_unknown_tools(**_kwargs):
        raise InvalidToolAssignmentsError("Tools not found or inactive: ghost_tool")

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents.SubAgentService, "create_sub_agent", reject_unknown_tools)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.create_sub_agent(
            subagents.SubAgentCreateRequest(
                name="Catalog Exactness Probe",
                description="Rejects unknown tool names before persistence.",
                tool_assignments=["ghost_tool"],
            ),
            id=str(uuid.uuid4()),
            current_user=SimpleNamespace(user_id="auth0|assignment-probe"),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc_info.value.detail == "Tools not found or inactive: ghost_tool"


@pytest.mark.asyncio
async def test_update_subagent_returns_422_for_unknown_tool_names(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_admin_check(_current_user):
        return None

    async def reject_unknown_tools(**_kwargs):
        raise InvalidToolAssignmentsError("Tools not found or inactive: inactive_tool")

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents.SubAgentService, "update_sub_agent", reject_unknown_tools)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.update_sub_agent(
            subagents.SubAgentUpdateRequest(tool_assignments=["inactive_tool"]),
            id=str(uuid.uuid4()),
            subagent_id=str(uuid.uuid4()),
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc_info.value.detail == "Tools not found or inactive: inactive_tool"


@pytest.mark.asyncio
async def test_create_subagent_returns_422_for_duplicate_tool_names(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_admin_check(_current_user):
        return None

    async def reject_duplicate_tools(**_kwargs):
        raise InvalidToolAssignmentsError("Duplicate tool assignment name at index 1: 'search_web'")

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents.SubAgentService, "create_sub_agent", reject_duplicate_tools)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.create_sub_agent(
            subagents.SubAgentCreateRequest(
                name="Duplicate Assignment Probe",
                description="Rejects duplicate persisted assignments.",
                tool_assignments=["search_web", "search_web"],
            ),
            id=str(uuid.uuid4()),
            current_user=SimpleNamespace(user_id="auth0|assignment-probe"),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc_info.value.detail == "Duplicate tool assignment name at index 1: 'search_web'"


@pytest.mark.asyncio
async def test_update_subagent_returns_422_for_non_exact_tool_name(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_admin_check(_current_user):
        return None

    async def reject_non_exact_tool(**_kwargs):
        raise InvalidToolAssignmentsError(
            "tool_assignments[0] must match the catalog name exactly without surrounding whitespace"
        )

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents.SubAgentService, "update_sub_agent", reject_non_exact_tool)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.update_sub_agent(
            subagents.SubAgentUpdateRequest(tool_assignments=[" search_web"]),
            id=str(uuid.uuid4()),
            subagent_id=str(uuid.uuid4()),
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert (
        exc_info.value.detail
        == "tool_assignments[0] must match the catalog name exactly without surrounding whitespace"
    )
