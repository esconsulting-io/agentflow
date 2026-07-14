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


async def test_background_approval_timeout_budget_extends_execution_timeout() -> None:
    assert processor._timeout_with_approval_budget(10, ApprovalConfig(timeout_seconds=1200)) == 1210
    assert (
        processor._timeout_with_approval_budget(
            10,
            ApprovalConfig(timeout_seconds=1200, escalate_on_timeout=True),
        )
        == 2410
    )
    assert processor._timeout_with_approval_budget(10, None) == 10
