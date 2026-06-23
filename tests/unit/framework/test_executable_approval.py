import asyncio
from types import SimpleNamespace

import pytest

from framework.exceptions import ToolExecutionError
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import EventType, ExecutionContext
from framework.services.executable_approval import handle_executable_approval_workflow

pytestmark = pytest.mark.unit


class _MalformedApprovalManager:
    async def register_pending_request(self, _request, _config):
        future = asyncio.get_running_loop().create_future()
        future.set_result(
            SimpleNamespace(
                status=ApprovalStatus.APPROVED,
                modified_arguments=["not", "an", "object"],
                approver="tester",
                auto_approved=False,
            )
        )
        return future

    async def _cleanup_request(self, _request_id):
        return None


@pytest.mark.asyncio
async def test_approval_workflow_rejects_non_object_modified_arguments(monkeypatch):
    monkeypatch.setattr(
        "framework.services.executable_approval.get_approval_manager",
        lambda: _MalformedApprovalManager(),
    )

    workflow = handle_executable_approval_workflow(
        tool_id="tool_1",
        tool_name="approval_tool",
        arguments={"path": "/tmp/example"},
        description="Approval tool",
        approval_config=ApprovalConfig(timeout_seconds=30),
        context=ExecutionContext(call_id="call_1"),
        agent_name="TestAgent",
    )

    first_event = await anext(workflow)
    assert first_event.type == EventType.APPROVAL_REQUIRED

    with pytest.raises(ToolExecutionError) as exc_info:
        await anext(workflow)

    assert exc_info.value.error_type == "APPROVAL_ARGUMENT_VALIDATION"
