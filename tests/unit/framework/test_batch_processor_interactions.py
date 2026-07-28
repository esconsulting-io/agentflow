from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import BaseModel
import pytest

from framework.batch import processor
from framework.context.tool_context import clear_context
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import Event, EventType
from framework.services.approval_manager import get_approval_manager
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.goal_service import GoalContinuationRequestRecord
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _goal_snapshot() -> GoalSnapshot:
    now = datetime(2026, 7, 3, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book the meeting",
            status="waiting",
            version=2,
            created_at=now,
            updated_at=now,
        )
    )


def _continuation_record() -> GoalContinuationRequestRecord:
    return GoalContinuationRequestRecord(
        snapshot=_goal_snapshot(),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type="continuation_requested",
        continuation_status="active",
    )


async def test_goal_continuation_job_requeues_when_conversation_run_is_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner
    from framework.services.goal_service import GoalService

    active_run = SimpleNamespace(id="run_active", root_call_id="root_active")
    defer_error = GoalBackgroundRunInFlightError(conversation_id="conv_1", active_run=active_run)
    retry_processing_job = AsyncMock(return_value=True)
    save_results = AsyncMock()
    mark_failed = AsyncMock()
    mark_completed = AsyncMock()

    async def _heartbeat_processing_lease(**kwargs):
        await kwargs["stop_event"].wait()

    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=True))
    monkeypatch.setattr(processor, "retry_processing_job", retry_processing_job)
    monkeypatch.setattr(processor, "save_results", save_results)
    monkeypatch.setattr(processor, "mark_failed", mark_failed)
    monkeypatch.setattr(processor, "mark_completed", mark_completed)
    monkeypatch.setattr(processor, "_heartbeat_processing_lease", _heartbeat_processing_lease)
    monkeypatch.setattr(GoalService, "get_continuation_request_record", AsyncMock(return_value=_continuation_record()))
    monkeypatch.setattr(goal_continuation_runner, "run_goal_continuation_follow_up", AsyncMock(side_effect=defer_error))

    await processor.process_goal_continuation_follow_up_job(
        job_id="job_1",
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        user_id=canonical_test_user_id("auth0|user_1"),
    )

    retry_processing_job.assert_awaited_once()
    save_results.assert_not_awaited()
    mark_failed.assert_not_awaited()
    mark_completed.assert_not_awaited()


async def test_child_message_wake_job_requeues_instead_of_reporting_failed_follow_up_as_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retry_processing_job = AsyncMock(return_value=True)
    save_results = AsyncMock()
    mark_failed = AsyncMock()
    mark_completed = AsyncMock()

    async def _heartbeat_processing_lease(**kwargs):
        await kwargs["stop_event"].wait()

    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=True))
    monkeypatch.setattr(processor, "get_status", AsyncMock(return_value={"status": "processing"}))
    monkeypatch.setattr(processor, "wake_parent_with_child_message", AsyncMock(side_effect=RuntimeError("wake failed")))
    monkeypatch.setattr(processor, "retry_processing_job", retry_processing_job)
    monkeypatch.setattr(processor, "save_results", save_results)
    monkeypatch.setattr(processor, "mark_failed", mark_failed)
    monkeypatch.setattr(processor, "mark_completed", mark_completed)
    monkeypatch.setattr(processor, "_heartbeat_processing_lease", _heartbeat_processing_lease)

    await processor.process_child_message_wake_job(
        job_id="wake_job_1",
        child_job_id="child_job_1",
        conversation_id="conv_1",
        sub_agent_name="ResearchAgent",
        child_call_id="child_call_1",
        message="Need a decision.",
        wants_reply=True,
        seq=12,
    )

    retry_processing_job.assert_awaited_once_with(
        "wake_job_1",
        "wake failed",
        max_attempts=processor.CHILD_MESSAGE_WAKE_JOB_MAX_ATTEMPTS,
    )
    save_results.assert_not_awaited()
    mark_failed.assert_not_awaited()
    mark_completed.assert_not_awaited()


async def test_delayed_child_message_wake_does_not_claim_completed_child_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wake_parent = AsyncMock()

    async def _heartbeat_processing_lease(**kwargs):
        await kwargs["stop_event"].wait()

    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=True))
    monkeypatch.setattr(processor, "get_status", AsyncMock(return_value={"status": "completed"}))
    monkeypatch.setattr(processor, "wake_parent_with_child_message", wake_parent)
    monkeypatch.setattr(processor, "save_results", AsyncMock())
    monkeypatch.setattr(processor, "mark_completed", AsyncMock())
    monkeypatch.setattr(processor, "_heartbeat_processing_lease", _heartbeat_processing_lease)

    await processor.process_child_message_wake_job(
        job_id="wake_job_1",
        child_job_id="child_job_1",
        conversation_id="conv_1",
        sub_agent_name="ResearchAgent",
        child_call_id="child_call_1",
        message="The answer is 42.",
        wants_reply=True,
        seq=12,
    )

    wake_parent.assert_awaited_once_with(
        job_id="child_job_1",
        conversation_id="conv_1",
        sub_agent_name="ResearchAgent",
        child_call_id="child_call_1",
        message="The answer is 42.",
        wants_reply=False,
        seq=12,
        child_is_terminal=True,
    )


async def test_background_sub_agent_interaction_projects_marker_without_duplicate_part(monkeypatch: pytest.MonkeyPatch):
    projected = []
    persisted = []

    async def _sync_background_interaction_marker(**kwargs):
        projected.append(kwargs)

    async def _persist_background_interaction_event(**kwargs):
        persisted.append(kwargs)

    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="nested-tool-call",
            content={"id": "approval-1", "tool_name": "send_email"},
        )

    monkeypatch.setattr(processor, "_sync_background_interaction_marker", _sync_background_interaction_marker)
    monkeypatch.setattr(processor, "_persist_background_interaction_event", _persist_background_interaction_event)

    await processor._consume_background_runner_events(
        runner=_runner(),
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
        tool_call_id="sub-agent-call",
    )

    assert persisted == []
    assert len(projected) == 1
    assert projected[0]["role"] == "sub-agent"


async def test_background_sub_agent_boundary_interaction_persists_part(monkeypatch: pytest.MonkeyPatch):
    projected = []
    persisted = []

    async def _sync_background_interaction_marker(**kwargs):
        projected.append(kwargs)

    async def _persist_background_interaction_event(**kwargs):
        persisted.append(kwargs)

    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="sub-agent-call",
            content={"id": "approval-1", "tool_name": "ResearchAgent"},
        )

    monkeypatch.setattr(processor, "_sync_background_interaction_marker", _sync_background_interaction_marker)
    monkeypatch.setattr(processor, "_persist_background_interaction_event", _persist_background_interaction_event)

    await processor._consume_background_runner_events(
        runner=_runner(),
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
        tool_call_id="sub-agent-call",
    )

    assert projected == []
    assert len(persisted) == 1
    assert persisted[0]["role"] == "sub-agent"


async def test_background_tool_interaction_still_persists_event_and_marker(monkeypatch: pytest.MonkeyPatch):
    persisted = []

    async def _persist_background_interaction_event(**kwargs):
        persisted.append(kwargs)

    async def _runner():
        yield Event(
            type=EventType.QUESTION_REQUIRED,
            call_id="call-1",
            content={"id": "question-1", "question": "Need input?"},
        )

    monkeypatch.setattr(processor, "_persist_background_interaction_event", _persist_background_interaction_event)

    await processor._consume_background_runner_events(
        runner=_runner(),
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="tool",
        tool_call_id="call-1",
    )

    assert len(persisted) == 1
    assert persisted[0]["role"] == "tool"


async def test_approved_sub_agent_runner_gates_child_until_approved() -> None:
    class HandoffInput(BaseModel):
        message: str
        blocking: bool = True

    class FakeSubAgent:
        id = "sub-agent-id"
        args_schema = HandoffInput
        description = "Needs approval"
        control_field_names = frozenset({"blocking"})

        def __init__(self) -> None:
            self.ran = False

        def get_display_metadata(self):
            return {"display_name": "Approval Sub"}

        async def execute_as_tool(self, message: str, **kwargs):
            self.ran = True
            yield Event.end(
                call_id=kwargs["call_id"],
                parent_call_id=kwargs["parent_call_id"],
                root_call_id=kwargs["root_call_id"],
                result={"message": message},
            )

    get_approval_manager.cache_clear()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|approval-user"),
        agent_id="agent-parent",
    )
    try:
        sub_agent = FakeSubAgent()
        runner = processor._approved_sub_agent_runner(
            sub_agent=sub_agent,
            approval_config=ApprovalConfig(timeout_seconds=30),
            raw_args='{"message":"go"}',
            tool_call_id="call-child",
            tool_name="FakeSubAgent",
            conversation_id=None,
            message_id=None,
            parent_call_id="call-parent",
            root_call_id="call-root",
            cancellation_token=asyncio.Event(),
            runner_kwargs={
                "call_id": "call-child",
                "parent_call_id": "call-parent",
                "root_call_id": "call-root",
            },
        )
        iterator = runner.__aiter__()
        required = await iterator.__anext__()

        assert required.type == EventType.APPROVAL_REQUIRED
        assert required.call_id == "call-child"
        assert required.parent_call_id == "call-parent"
        assert sub_agent.ran is False

        await get_approval_manager().respond_to_approval(
            required.content["id"],
            ApprovalStatus.APPROVED,
            canonical_test_user_id("auth0|approval-user"),
            modified_arguments={"message": "approved"},
        )

        approved = await iterator.__anext__()
        assert approved.type == EventType.APPROVAL_APPROVED
        terminal = await iterator.__anext__()
        assert terminal.type == EventType.END
        assert terminal.content["result"]["message"] == '{"message": "approved", "blocking": false}'
        assert sub_agent.ran is True
    finally:
        clear_context()
        get_approval_manager.cache_clear()


async def test_background_sub_agent_job_passes_blocking_false_to_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    class HandoffInput(BaseModel):
        message: str
        blocking: bool = True

    class FakeSubAgent:
        args_schema = HandoffInput
        control_field_names = frozenset({"blocking"})

        def __init__(self) -> None:
            self.blocking = None

        async def execute_as_tool(self, message: str, **kwargs):
            self.blocking = kwargs.get("blocking")
            yield Event.end(
                call_id=kwargs["call_id"],
                parent_call_id=kwargs["parent_call_id"],
                root_call_id=kwargs["root_call_id"],
                result={"message": message},
            )

    async def _execute_background_job(**kwargs):
        try:
            async for _event in kwargs["runner"]:
                pass
        finally:
            await processor.deregister_call(kwargs["tool_call_id"])

    sub_agent = FakeSubAgent()
    monkeypatch.setattr(processor, "_execute_background_job", _execute_background_job)

    await processor.process_sub_agent_job(
        job_id="job-bg",
        sub_agent=sub_agent,
        raw_args='{"message":"go","blocking":false}',
        tool_call_id="call-bg",
        tool_name="FakeSubAgent",
        conversation_id=None,
        message_id=None,
        parent_call_id="parent-bg",
        root_call_id="root-bg",
        scoped_history=[],
        depth=1,
    )

    assert sub_agent.blocking is False


async def test_background_execution_timeout_pauses_while_waiting_for_user() -> None:
    assert processor._remaining_execution_timeout(10, elapsed=1200, waiting_for_user=True) == 10
    assert processor._remaining_execution_timeout(10, elapsed=3, waiting_for_user=False) == 7


async def test_background_runner_excludes_approval_wait_from_execution_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_decision = asyncio.Event()
    execution_finished = asyncio.Event()
    approval_wait_started = asyncio.Event()
    approval_wait_finished = asyncio.Event()
    clock_values = iter((0.0, 0.0, 1200.0, 1201.0))
    clock_calls = 0

    def _monotonic() -> float:
        nonlocal clock_calls
        clock_calls += 1
        if clock_calls == 2:
            approval_wait_started.set()
        elif clock_calls == 3:
            approval_wait_finished.set()
        return next(clock_values)

    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        await approval_decision.wait()
        yield Event(
            type=EventType.APPROVAL_APPROVED,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        await execution_finished.wait()
        yield Event.end(call_id="call-1", result={"success": True})

    monkeypatch.setattr(processor, "monotonic", _monotonic)
    result_task = asyncio.create_task(
        processor._await_background_runner_result(
            runner=_runner(),
            conversation_id=None,
            root_call_id=None,
            job_id="job-1",
            role="tool",
            tool_call_id="call-1",
            cancellation_token=asyncio.Event(),
            timeout_seconds=2,
        )
    )
    await approval_wait_started.wait()
    approval_decision.set()
    await approval_wait_finished.wait()
    execution_finished.set()
    result, status = await result_task

    assert result == {"success": True}
    assert status == "completed"


async def test_background_runner_times_out_when_execution_budget_is_exhausted() -> None:
    async def _runner():
        await asyncio.Event().wait()
        yield Event.end(call_id="call-1", result={"success": True})

    with pytest.raises(asyncio.TimeoutError):
        await processor._await_background_runner_result(
            runner=_runner(),
            conversation_id=None,
            root_call_id=None,
            job_id="job-1",
            role="tool",
            tool_call_id="call-1",
            cancellation_token=asyncio.Event(),
            timeout_seconds=0,
        )


async def test_background_runner_reports_approval_wait_state_changes() -> None:
    interaction_state_changes: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()

    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        yield Event(
            type=EventType.APPROVAL_PENDING,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        yield Event(
            type=EventType.APPROVAL_APPROVED,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        yield Event.end(call_id="call-1", result={"success": True})

    result, status = await processor._consume_background_runner_events(
        runner=_runner(),
        conversation_id=None,
        root_call_id=None,
        job_id="job-1",
        role="tool",
        tool_call_id="call-1",
        interaction_state_changes=interaction_state_changes,
    )

    assert result == {"success": True}
    assert status == "completed"
    assert interaction_state_changes.get_nowait() == ("approval-1", True)
    assert interaction_state_changes.get_nowait() == ("approval-1", False)
    assert interaction_state_changes.empty()


async def test_background_approval_pending_heartbeat_is_transport_only(monkeypatch: pytest.MonkeyPatch) -> None:
    record_interaction_event = AsyncMock()
    sync_marker = AsyncMock()
    monkeypatch.setattr(processor.ExecutionService, "record_interaction_event", record_interaction_event)
    monkeypatch.setattr(processor, "_sync_background_interaction_marker", sync_marker)

    await processor._persist_background_interaction_event(
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="tool",
        event=Event(
            type=EventType.APPROVAL_PENDING,
            call_id="call-1",
            content={"id": "approval-1"},
        ),
    )

    record_interaction_event.assert_not_awaited()
    sync_marker.assert_not_awaited()


async def test_nested_approval_pending_heartbeat_keeps_marker_active(monkeypatch: pytest.MonkeyPatch) -> None:
    approval_marker_id = processor._background_interaction_marker_id("conv-1", "needs_approval", "approval-1")
    reply_marker_id = processor._background_interaction_marker_id("conv-1", "needs_reply", "approval-1")
    get_marker = AsyncMock(
        return_value=SimpleNamespace(
            state="active",
            value={},
            resolved_at=None,
        )
    )
    create_marker = AsyncMock()
    update_marker = AsyncMock()
    resolve_marker = AsyncMock()
    monkeypatch.setattr(processor.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(processor.ConversationService, "create_marker", create_marker)
    monkeypatch.setattr(processor.ConversationService, "update_marker", update_marker)
    monkeypatch.setattr(processor.ConversationService, "resolve_marker", resolve_marker)

    await processor._sync_background_interaction_marker(
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
        event=Event(
            type=EventType.APPROVAL_PENDING,
            call_id="nested-call",
            content={"id": "approval-1", "escalated": True},
        ),
    )

    get_marker.assert_awaited_once_with(approval_marker_id)
    update_marker.assert_awaited_once_with(
        approval_marker_id,
        state="active",
        value={
            "request_id": "approval-1",
            "call_id": "nested-call",
            "parent_call_id": None,
            "root_call_id": "root-1",
            "background": True,
            "job_id": "job-1",
            "role": "sub-agent",
            "escalated": True,
        },
    )
    assert update_marker.await_args.args[0] != reply_marker_id
    assert update_marker.await_args.kwargs["state"] == "active"
    assert update_marker.await_args.kwargs["value"]["escalated"] is True
    create_marker.assert_not_awaited()
    resolve_marker.assert_not_awaited()


async def test_repeated_approval_pending_heartbeat_does_not_rewrite_unchanged_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker_value = {
        "request_id": "approval-1",
        "call_id": "nested-call",
        "parent_call_id": None,
        "root_call_id": "root-1",
        "background": True,
        "job_id": "job-1",
        "role": "sub-agent",
        "escalated": True,
    }
    get_marker = AsyncMock(
        return_value=SimpleNamespace(
            state="active",
            value=marker_value,
            resolved_at=None,
        )
    )
    update_marker = AsyncMock()
    monkeypatch.setattr(processor.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(processor.ConversationService, "update_marker", update_marker)

    await processor._sync_background_interaction_marker(
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
        event=Event(
            type=EventType.APPROVAL_PENDING,
            call_id="nested-call",
            content={"id": "approval-1", "escalated": True},
        ),
    )

    update_marker.assert_not_awaited()
