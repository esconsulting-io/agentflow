import asyncio
from types import SimpleNamespace

import pytest

from framework.exceptions import ToolExecutionError
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import EventType, ExecutionContext
from framework.services.executable_approval import handle_executable_approval_workflow
from framework.tools.tool import Tool

pytestmark = pytest.mark.unit


class _MalformedApprovalManager:
    async def register_pending_request(self, _request, _config):
        future = asyncio.get_running_loop().create_future()
        future.set_result(
            SimpleNamespace(
                status=ApprovalStatus.APPROVED,
                modified_arguments=["not", "an", "object"],
                approver="tester",
            )
        )
        return future

    async def cleanup_request(self, _request_id):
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


@pytest.mark.asyncio
async def test_automated_workflow_rejects_tools_that_need_approval():
    tool = Tool(
        name="headless_approval_probe",
        description="approval probe",
        func=lambda: {"ok": True},
        approval_config=ApprovalConfig(timeout_seconds=30),
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        async for _event in tool.run(
            input="{}",
            call_id="approval_call",
            request_context=RuntimeContext(automated=True, origin_type="workflow_chat"),
        ):
            pass

    error = exc_info.value
    assert error.error_type == "HEADLESS_APPROVAL_REQUIRED"
    assert error.is_retryable is False
    assert error.execution_id == "approval_call"
    assert error.details == {
        "origin_type": "workflow_chat",
        "automated": True,
        "requires_approval": True,
        "show_prompt_to_user": False,
    }


@pytest.mark.asyncio
async def test_automated_workflow_allows_explicit_never_approval_policy():
    tool = Tool(
        name="headless_approval_never_probe",
        description="approval probe",
        func=lambda: {"ok": True},
        approval_config=ApprovalConfig(timeout_seconds=30),
    )

    events = [
        event
        async for event in tool.run(
            input="{}",
            call_id="approval_call",
            request_context=RuntimeContext(
                automated=True,
                origin_type="workflow_chat",
                tool_approval_policies={"never": ["headless_approval_never_probe"]},
            ),
        )
    ]

    assert any(event.type == EventType.END for event in events)


@pytest.mark.asyncio
async def test_simulated_workflow_blocks_approval_tool_even_with_never_policy():
    tool = Tool(
        name="simulated_action_probe",
        description="approval probe",
        func=lambda: {"ok": True},
        approval_config=ApprovalConfig(timeout_seconds=30),
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        async for _event in tool.run(
            input="{}",
            call_id="simulation_call",
            request_context=RuntimeContext(
                automated=True,
                simulate=True,
                origin_type="workflow_chat",
                tool_approval_policies={"never": ["simulated_action_probe"]},
            ),
        ):
            pass

    error = exc_info.value
    assert error.error_type == "WORKFLOW_SIMULATION_SIDE_EFFECT_BLOCKED"
    assert error.is_retryable is False
    assert error.execution_id == "simulation_call"
    assert error.details == {
        "origin_type": "workflow_chat",
        "simulate": True,
        "executable_kind": "tool",
        "requires_approval": True,
    }


@pytest.mark.asyncio
async def test_simulated_workflow_blocks_unclassified_tool_without_approval_config():
    tool = Tool(
        name="simulated_unclassified_probe",
        description="action probe",
        func=lambda: {"ok": True},
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        async for _event in tool.run(
            input="{}",
            call_id="simulation_call",
            request_context=RuntimeContext(
                automated=True,
                simulate=True,
                origin_type="workflow_chat",
            ),
        ):
            pass

    error = exc_info.value
    assert error.error_type == "WORKFLOW_SIMULATION_SIDE_EFFECT_BLOCKED"
    assert error.is_retryable is False
    assert error.execution_id == "simulation_call"
    assert error.details == {
        "origin_type": "workflow_chat",
        "simulate": True,
        "executable_kind": "tool",
        "requires_approval": False,
    }


@pytest.mark.asyncio
async def test_simulated_workflow_allows_explicit_simulation_safe_tool():
    tool = Tool(
        name="simulated_read_probe",
        description="read probe",
        func=lambda: {"ok": True},
        simulation_safe=True,
    )

    events = [
        event
        async for event in tool.run(
            input="{}",
            request_context=RuntimeContext(
                automated=True,
                simulate=True,
                origin_type="workflow_chat",
            ),
        )
    ]

    assert any(event.type == EventType.END for event in events)


@pytest.mark.asyncio
async def test_simulated_workflow_requires_exact_boolean_flag():
    tool = Tool(
        name="simulated_action_probe",
        description="approval probe",
        func=lambda: {"ok": True},
        approval_config=ApprovalConfig(timeout_seconds=30),
    )
    request_context = RuntimeContext(
        origin_type="workflow_chat",
        tool_approval_policies={"never": ["simulated_action_probe"]},
    )
    request_context.simulate = "true"

    events = [
        event
        async for event in tool.run(
            input="{}",
            request_context=request_context,
        )
    ]

    assert any(event.type == EventType.END for event in events)


@pytest.mark.asyncio
async def test_automated_workflow_rejects_user_prompt_tools():
    tool = Tool(
        name="headless_user_prompt_probe",
        description="prompt probe",
        func=lambda: {"ok": True},
        show_prompt_to_user=True,
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        async for _event in tool.run(
            input="{}",
            call_id="prompt_call",
            request_context=RuntimeContext(automated=True, origin_type="workflow_chat"),
        ):
            pass

    error = exc_info.value
    assert error.error_type == "HEADLESS_USER_INTERACTION_REQUIRED"
    assert error.is_retryable is False
    assert error.details == {
        "origin_type": "workflow_chat",
        "automated": True,
        "requires_approval": False,
        "show_prompt_to_user": True,
    }
