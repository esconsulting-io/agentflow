import asyncio
from contextlib import asynccontextmanager

import pytest

from framework.exceptions import ToolExecutionError
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalOrphanedError,
    ApprovalResponse,
    ApprovalStatus,
)
from framework.models.executable import EventType, ExecutionContext
from framework.services.executable_approval import handle_executable_approval_workflow
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from framework.tools.tool import Tool

pytestmark = pytest.mark.unit


def _runtime(request_context: RuntimeContext, *, call_id: str) -> ToolRuntimeContext:
    return build_tool_runtime_context(call_id=call_id, request_context=request_context)


class _SimultaneousEscalationApprovalManager:
    async def register_pending_request(self, _request, *, escalate_on_timeout):
        _ = escalate_on_timeout
        self.future = asyncio.get_running_loop().create_future()
        return self.future

    async def wait_for_escalation(self, _request_id, future):
        future.set_result(
            ApprovalResponse(
                request_id=_request_id,
                status=ApprovalStatus.APPROVED,
                modified_arguments=None,
                approver="tester",
            )
        )
        return True

    async def cleanup_request(self, _request_id):
        return None


class _EscalatingPendingApprovalManager:
    async def register_pending_request(self, _request, *, escalate_on_timeout):
        _ = escalate_on_timeout
        return asyncio.get_running_loop().create_future()

    async def wait_for_escalation(self, _request_id, _future):
        return True

    async def cleanup_request(self, _request_id):
        return None


class _ApprovedApprovalManager:
    async def register_pending_request(self, _request, *, escalate_on_timeout):
        _ = escalate_on_timeout
        future = asyncio.get_running_loop().create_future()
        future.set_result(
            ApprovalResponse(
                request_id=_request.id,
                status=ApprovalStatus.APPROVED,
                modified_arguments=None,
                approver="tester",
            )
        )
        return future

    async def cleanup_request(self, _request_id):
        return None


class _PendingApprovalManager:
    def __init__(self) -> None:
        self.future = None
        self.cancelled = False
        self.cleaned = False

    async def register_pending_request(self, _request, *, escalate_on_timeout):
        _ = escalate_on_timeout
        self.future = asyncio.get_running_loop().create_future()
        return self.future

    async def cancel_approval(self, _request_id, *, reason, canceller_id):
        self.cancelled = True
        return True

    async def cleanup_request(self, _request_id):
        self.cleaned = True


class _OrphanedRegistrationApprovalManager:
    request_id: str | None = None

    async def register_pending_request(self, request, *, escalate_on_timeout):
        _ = escalate_on_timeout
        self.request_id = request.id
        raise ApprovalOrphanedError(request.id)


@pytest.mark.asyncio
async def test_approval_workflow_reports_registration_time_orphan(monkeypatch):
    manager = _OrphanedRegistrationApprovalManager()
    monkeypatch.setattr(
        "framework.services.executable_approval.get_approval_manager",
        lambda: manager,
    )
    arguments = {"path": "/tmp/example"}
    workflow = handle_executable_approval_workflow(
        tool_id="tool_1",
        tool_name="approval_tool",
        arguments=arguments,
        description="Approval tool",
        approval_config=ApprovalConfig(timeout_seconds=None),
        context=ExecutionContext(call_id="call_1"),
        agent_name="TestAgent",
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        await anext(workflow)

    assert exc_info.value.error_type == "APPROVAL_ORPHANED"
    assert exc_info.value.tool_name == "approval_tool"
    assert exc_info.value.inputs == arguments
    assert exc_info.value.execution_id == "call_1"
    assert exc_info.value.is_retryable is False
    assert exc_info.value.details == {
        "approval_request_id": manager.request_id,
        "reason": (
            f"Approval request '{manager.request_id}' is orphaned; the original tool execution is no longer running"
        ),
    }


@pytest.mark.asyncio
async def test_approval_workflow_emits_escalation_when_response_completes_same_tick(monkeypatch):
    monkeypatch.setattr(
        "framework.services.executable_approval.get_approval_manager",
        lambda: _SimultaneousEscalationApprovalManager(),
    )

    workflow = handle_executable_approval_workflow(
        tool_id="tool_1",
        tool_name="approval_tool",
        arguments={"path": "/tmp/example"},
        description="Approval tool",
        approval_config=ApprovalConfig(timeout_seconds=30, escalate_on_timeout=True),
        context=ExecutionContext(call_id="call_1"),
        agent_name="TestAgent",
    )

    events = [event async for event in workflow]

    assert [event.type for event in events] == [
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_APPROVED,
    ]


@pytest.mark.asyncio
async def test_approval_pending_heartbeat_preserves_escalation(monkeypatch):
    monkeypatch.setattr(
        "framework.services.executable_approval.get_approval_manager",
        lambda: _EscalatingPendingApprovalManager(),
    )
    monkeypatch.setattr("framework.services.executable_approval.APPROVAL_PENDING_HEARTBEAT_SECONDS", 0.01)

    workflow = handle_executable_approval_workflow(
        tool_id="tool_1",
        tool_name="approval_tool",
        arguments={"path": "/tmp/example"},
        description="Approval tool",
        approval_config=ApprovalConfig(timeout_seconds=30, escalate_on_timeout=True),
        context=ExecutionContext(call_id="call_1"),
        agent_name="TestAgent",
    )

    assert (await anext(workflow)).type == EventType.APPROVAL_REQUIRED
    assert (await anext(workflow)).type == EventType.APPROVAL_ESCALATED
    pending_event = await anext(workflow)

    assert pending_event.type == EventType.APPROVAL_PENDING
    assert pending_event.content["escalated"] is True
    await workflow.aclose()


@pytest.mark.asyncio
async def test_closing_pending_approval_cleans_wait_tasks(monkeypatch):
    manager = _PendingApprovalManager()
    monkeypatch.setattr(
        "framework.services.executable_approval.get_approval_manager",
        lambda: manager,
    )
    monkeypatch.setattr("framework.services.executable_approval.APPROVAL_PENDING_HEARTBEAT_SECONDS", 0)
    workflow = handle_executable_approval_workflow(
        tool_id="tool_1",
        tool_name="approval_tool",
        arguments={"path": "/tmp/example"},
        description="Approval tool",
        approval_config=ApprovalConfig(timeout_seconds=30),
        context=ExecutionContext(call_id="call_1"),
        agent_name="TestAgent",
    )

    assert (await anext(workflow)).type == EventType.APPROVAL_REQUIRED
    assert (await anext(workflow)).type == EventType.APPROVAL_PENDING

    await workflow.aclose()
    await asyncio.sleep(0)

    assert manager.cancelled is True
    assert manager.cleaned is True
    assert manager.future is not None
    assert manager.future.cancelled() is True
    assert all(
        "_await_approval_response" not in task.get_coro().__qualname__
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
    )


@pytest.mark.asyncio
async def test_noninteractive_workflow_emits_approval_request(monkeypatch):
    monkeypatch.setattr(
        "framework.services.executable_approval.get_approval_manager",
        lambda: _ApprovedApprovalManager(),
    )
    tool = Tool(
        name="headless_approval_probe",
        description="approval probe",
        func=lambda: {"ok": True},
        approval_config=ApprovalConfig(timeout_seconds=30),
    )

    events = [
        event
        async for event in tool.run(
            input="{}",
            call_id="approval_call",
            runtime=_runtime(
                RuntimeContext(automated=True, origin_type="system_chat"),
                call_id="approval_call",
            ),
        )
    ]

    assert any(event.type == EventType.APPROVAL_REQUIRED for event in events)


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
            runtime=_runtime(
                RuntimeContext(
                    automated=True,
                    origin_type="workflow_chat",
                    tool_approval_policies={"never": ["headless_approval_never_probe"]},
                ),
                call_id="approval_call",
            ),
        )
    ]

    assert any(event.type == EventType.END for event in events)


@pytest.mark.asyncio
async def test_tool_enters_execution_guard_for_side_effect() -> None:
    lifecycle: list[str] = []

    @asynccontextmanager
    async def authority_context():
        lifecycle.append("entered")
        try:
            yield
        finally:
            lifecycle.append("exited")

    tool = Tool(
        name="leased_tool",
        description="leased tool",
        func=lambda: lifecycle.append("side_effect") or {"ok": True},
    )
    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="leased_call"),
            input="{}",
            call_id="leased_call",
            execution_guard=authority_context(),
        )
    ]

    assert any(event.type == EventType.END for event in events)
    assert lifecycle == ["entered", "side_effect", "exited"]


@pytest.mark.asyncio
async def test_tool_enters_execution_guard_after_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    lifecycle: list[str] = []

    @asynccontextmanager
    async def authority_context():
        lifecycle.append("entered")
        try:
            yield
        finally:
            lifecycle.append("exited")

    monkeypatch.setattr(
        "framework.services.executable_approval.get_approval_manager",
        lambda: _ApprovedApprovalManager(),
    )
    monkeypatch.setattr("framework.tools.tool.is_interactive_client", lambda: True)
    tool = Tool(
        name="approved_leased_tool",
        description="approved leased tool",
        func=lambda: lifecycle.append("side_effect") or {"ok": True},
        approval_config=ApprovalConfig(timeout_seconds=30),
    )

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="approved_leased_call"),
            input="{}",
            call_id="approved_leased_call",
            execution_guard=authority_context(),
        )
    ]

    assert any(event.type == EventType.APPROVAL_APPROVED for event in events)
    assert any(event.type == EventType.END for event in events)
    assert lifecycle == ["entered", "side_effect", "exited"]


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
            runtime=_runtime(
                RuntimeContext(
                    automated=True,
                    simulate=True,
                    origin_type="workflow_chat",
                    tool_approval_policies={"never": ["simulated_action_probe"]},
                ),
                call_id="simulation_call",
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
            runtime=_runtime(
                RuntimeContext(
                    automated=True,
                    simulate=True,
                    origin_type="workflow_chat",
                ),
                call_id="simulation_call",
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
            runtime=_runtime(
                RuntimeContext(
                    automated=True,
                    simulate=True,
                    origin_type="workflow_chat",
                ),
                call_id="simulation_safe_call",
            ),
        )
    ]

    assert any(event.type == EventType.END for event in events)


@pytest.mark.asyncio
async def test_simulated_workflow_requires_exact_boolean_flag():
    request_context = RuntimeContext(
        origin_type="workflow_chat",
        tool_approval_policies={"never": ["simulated_action_probe"]},
    )
    request_context.simulate = "true"

    with pytest.raises(ValueError, match="simulate"):
        build_tool_runtime_context(call_id="invalid_simulation_call", request_context=request_context)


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
            runtime=_runtime(
                RuntimeContext(automated=True, origin_type="workflow_chat"),
                call_id="prompt_call",
            ),
        ):
            pass

    error = exc_info.value
    assert error.error_type == "HEADLESS_USER_INTERACTION_REQUIRED"
    assert error.is_retryable is False
    assert error.details == {"show_prompt_to_user": True}


@pytest.mark.asyncio
async def test_automated_workflow_rejects_approval_prompt_tools_before_approval_wait():
    tool = Tool(
        name="headless_approval_prompt_probe",
        description="prompt and approval probe",
        func=lambda: {"ok": True},
        show_prompt_to_user=True,
        approval_config=ApprovalConfig(timeout_seconds=30),
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        async for _event in tool.run(
            input="{}",
            call_id="prompt_call",
            runtime=_runtime(
                RuntimeContext(automated=True, origin_type="workflow_chat"),
                call_id="prompt_call",
            ),
        ):
            pass

    error = exc_info.value
    assert error.error_type == "HEADLESS_USER_INTERACTION_REQUIRED"
    assert error.is_retryable is False
    assert error.details == {"show_prompt_to_user": True}


@pytest.mark.asyncio
async def test_approval_workflow_trusts_caller_resolved_config_despite_ambient_never(
    monkeypatch,
):
    """Ambient never must not flip a caller-resolved enabled approval_config."""
    from framework.context.tool_context import clear_context, ensure_request_cache, set_tool_approval_policies

    clear_context()
    ensure_request_cache()
    set_tool_approval_policies({"never": ["approval_tool"]})
    monkeypatch.setattr(
        "framework.services.executable_approval.get_approval_manager",
        lambda: _SimultaneousEscalationApprovalManager(),
    )

    try:
        workflow = handle_executable_approval_workflow(
            tool_id="tool_1",
            tool_name="approval_tool",
            arguments={"path": "/tmp/example"},
            description="Approval tool",
            approval_config=ApprovalConfig(enabled=True, timeout_seconds=30, escalate_on_timeout=True),
            context=ExecutionContext(call_id="call_1"),
            agent_name="TestAgent",
        )
        events = [event async for event in workflow]
    finally:
        clear_context()

    assert [event.type for event in events] == [
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_APPROVED,
    ]
