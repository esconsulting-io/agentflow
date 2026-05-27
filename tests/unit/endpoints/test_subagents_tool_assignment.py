from types import SimpleNamespace
import uuid

from fastapi import HTTPException, status
import pytest

from app.endpoints import subagents
from framework.models.enums import ExecutionType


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
