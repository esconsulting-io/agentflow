from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.models.executable import Event, EventType
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot
from agentflow_core.workers.background_execution import _sync_background_interaction_marker, process_tool_job
from tests.fixtures.batch_jobs import make_batch_job_ownership


@pytest.fixture
def mocked_worker_persistence():
    """Keep these event/policy components at their existing mocked worker boundary.

    A typed claim is a component return value only, never a real DB grant.
    Marker behavior has its own focused cases below, so the marker store is a no-op here; terminal writer
    ownership and lease heartbeats belong to the real PostgreSQL worker/outbox flows, so the lease monitor
    returns at once as if the work finished first.
    """
    with (
        patch(
            "agentflow_core.workers.background_execution.ExecutionService.begin_queued_execution_part", new=AsyncMock()
        ),
        patch("agentflow_core.batch.processor.monitor_job_lease", new=AsyncMock(return_value=None)),
        patch(
            "agentflow_core.workers.background_execution.ConversationService.get_marker",
            new=AsyncMock(return_value=None),
        ),
        patch("agentflow_core.workers.background_execution.ConversationService.create_marker", new=AsyncMock()),
        patch("agentflow_core.workers.background_execution.ConversationService.update_marker", new=AsyncMock()),
        patch("agentflow_core.workers.background_execution.ConversationService.resolve_marker", new=AsyncMock()),
    ):
        yield


class ApprovalThenSuccessTool:
    async def run(self, **kwargs):  # type: ignore[override]
        self.runtime = kwargs["runtime"]
        call_id = kwargs["call_id"]
        parent_call_id = kwargs.get("parent_call_id")
        root_call_id = kwargs.get("root_call_id")
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content={"id": "appr_1", "tool_name": "sendEmail", "arguments": {"to": "x@example.com"}},
            metadata=None,
            seq=0,
        )
        yield Event.end(
            call_id=call_id,
            result={"ok": True},
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            metadata=None,
            seq=1,
        )


async def test_process_tool_job_persists_approval_and_completion_segments(mocked_worker_persistence):
    tool = ApprovalThenSuccessTool()
    seq_counter = {"value": 10}

    async def _reserve_conversation_part_seq_block(_conversation_id: str, block_size: int = 1):
        start = seq_counter["value"]
        seq_counter["value"] += block_size
        return start

    with (
        patch(
            "agentflow_core.workers.background_execution.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ),
        patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()),
        patch("agentflow_core.workers.background_execution.mark_completed", new=AsyncMock()),
        patch("agentflow_core.workers.background_execution.mark_failed", new=AsyncMock()),
        patch("agentflow_core.workers.background_execution.ExecutionService.complete_execution_part", new=AsyncMock()),
        patch(
            "agentflow_core.workers.background_execution.ExecutionService.record_interaction_event", new=AsyncMock()
        ) as record_event,
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(side_effect=_reserve_conversation_part_seq_block),
        ),
        patch("agentflow_core.workers.background_execution.finalize_background_job", new=AsyncMock()) as finalize_job,
    ):
        await process_tool_job(
            job_id="tool_t1",
            tool_obj=tool,
            executing_agent_id="executing-child-id",
            raw_args='{"to":"x@example.com","blocking":false}',
            tool_call_id="t1",
            tool_name="sendEmail",
            conversation_id="conv_test",
            message_id="msg_1",
            parent_call_id="a1",
            root_call_id="a1",
            runtime_snapshot=ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None),
        )

    assert tool.runtime.identity.agent_id == "executing-child-id"
    calls = record_event.await_args_list
    assert calls, "Expected approval/completion timeline persistence calls"
    has_approval_segment = any(
        kwargs.get("event_type") == "approval_required" and kwargs.get("background") is True for _, kwargs in calls
    )
    assert has_approval_segment, "Expected persisted approval_required segment for background tool"
    finalize_job.assert_awaited_once()
    assert finalize_job.await_args.kwargs["success"] is True


async def test_process_tool_job_continues_when_interaction_projection_fails(mocked_worker_persistence):
    tool = ApprovalThenSuccessTool()

    with (
        patch(
            "agentflow_core.workers.background_execution.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ),
        patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()) as save_results,
        patch("agentflow_core.workers.background_execution.mark_completed", new=AsyncMock()),
        patch("agentflow_core.workers.background_execution.mark_failed", new=AsyncMock()) as mark_failed,
        patch("agentflow_core.workers.background_execution.ExecutionService.complete_execution_part", new=AsyncMock()),
        patch(
            "agentflow_core.workers.background_execution.ExecutionService.record_interaction_event",
            new=AsyncMock(side_effect=Exception("projection unavailable")),
        ),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch("agentflow_core.workers.background_execution.finalize_background_job", new=AsyncMock()) as finalize_job,
    ):
        await process_tool_job(
            job_id="tool_t1",
            tool_obj=tool,
            raw_args='{"to":"x@example.com","blocking":false}',
            tool_call_id="t1",
            tool_name="sendEmail",
            conversation_id="conv_test",
            message_id="msg_1",
            parent_call_id="a1",
            root_call_id="a1",
            runtime_snapshot=ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None),
        )

    save_results.assert_awaited_once()
    mark_failed.assert_not_awaited()
    finalize_job.assert_awaited_once()
    assert finalize_job.await_args.kwargs["success"] is True


async def test_process_tool_job_triggers_follow_up_when_display_label_lookup_fails(mocked_worker_persistence):
    tool = ApprovalThenSuccessTool()

    with (
        patch(
            "agentflow_core.workers.background_execution.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ),
        patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()) as save_results,
        patch("agentflow_core.workers.background_execution.mark_completed", new=AsyncMock()),
        patch("agentflow_core.workers.background_execution.mark_failed", new=AsyncMock()) as mark_failed,
        patch("agentflow_core.workers.background_execution.ExecutionService.complete_execution_part", new=AsyncMock()),
        patch("agentflow_core.workers.background_execution.ExecutionService.record_interaction_event", new=AsyncMock()),
        patch(
            "agentflow_core.conversation_part_store.reserve_conversation_part_seq_block",
            new=AsyncMock(return_value=10),
        ),
        patch(
            "agentflow_core.workers.background_execution.get_database",
            new=AsyncMock(side_effect=ConnectionError("db down")),
        ),
        patch("agentflow_core.workers.background_execution.finalize_background_job", new=AsyncMock()) as finalize_job,
    ):
        await process_tool_job(
            job_id="tool_t1",
            tool_obj=tool,
            raw_args='{"to":"x@example.com","blocking":false}',
            tool_call_id="t1",
            tool_name="sendEmail",
            conversation_id="conv_test",
            message_id="msg_1",
            parent_call_id="a1",
            root_call_id="a1",
            runtime_snapshot=ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None),
        )

    save_results.assert_awaited_once()
    mark_failed.assert_not_awaited()
    finalize_job.assert_awaited_once()
    assert finalize_job.await_args.kwargs["success"] is True


async def test_background_sub_agent_question_required_creates_needs_reply_marker():
    event = Event(
        type=EventType.QUESTION_REQUIRED,
        call_id="ask_question_call",
        parent_call_id="sub_agent_call",
        root_call_id="root_1",
        content={"id": "question_1", "tool_name": "ask_question"},
    )

    with (
        patch(
            "agentflow_core.workers.background_execution.ConversationService.get_marker",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.workers.background_execution.ConversationService.create_marker", new=AsyncMock()
        ) as create_marker,
        patch(
            "agentflow_core.workers.background_execution.ConversationService.update_marker", new=AsyncMock()
        ) as update_marker,
        patch(
            "agentflow_core.workers.background_execution.ConversationService.resolve_marker", new=AsyncMock()
        ) as resolve_marker,
    ):
        await _sync_background_interaction_marker(
            conversation_id="conv_test",
            root_call_id="root_1",
            job_id="job_1",
            role="sub-agent",
            event=event,
        )

    create_marker.assert_awaited_once()
    kwargs = create_marker.await_args.kwargs
    assert kwargs["kind"] == "needs_reply"
    assert kwargs["source_type"] == "question_request"
    assert kwargs["source_id"] == "question_1"
    assert kwargs["value"]["background"] is True
    assert kwargs["value"]["role"] == "sub-agent"
    update_marker.assert_not_awaited()
    resolve_marker.assert_not_awaited()


async def test_background_sub_agent_approval_terminal_event_resolves_marker():
    event = Event(
        type=EventType.APPROVAL_APPROVED,
        call_id="send_email_call",
        parent_call_id="sub_agent_call",
        root_call_id="root_1",
        content={"id": "approval_1", "tool_name": "sendEmail"},
    )

    with (
        patch(
            "agentflow_core.workers.background_execution.ConversationService.get_marker", new=AsyncMock()
        ) as get_marker,
        patch(
            "agentflow_core.workers.background_execution.ConversationService.create_marker", new=AsyncMock()
        ) as create_marker,
        patch(
            "agentflow_core.workers.background_execution.ConversationService.update_marker", new=AsyncMock()
        ) as update_marker,
        patch(
            "agentflow_core.workers.background_execution.ConversationService.resolve_marker", new=AsyncMock()
        ) as resolve_marker,
    ):
        await _sync_background_interaction_marker(
            conversation_id="conv_test",
            root_call_id="root_1",
            job_id="job_1",
            role="sub-agent",
            event=event,
        )

    get_marker.assert_not_awaited()
    create_marker.assert_not_awaited()
    update_marker.assert_not_awaited()
    resolve_marker.assert_awaited_once()
    marker_id = resolve_marker.await_args.args[0]
    assert marker_id.startswith("cm_needs_approval_")


async def test_background_sub_agent_approval_escalated_keeps_marker_active():
    event = Event(
        type=EventType.APPROVAL_ESCALATED,
        call_id="send_email_call",
        parent_call_id="sub_agent_call",
        root_call_id="root_1",
        content={"id": "approval_1", "tool_name": "sendEmail"},
    )

    with (
        patch(
            "agentflow_core.workers.background_execution.ConversationService.get_marker",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    state="resolved",
                    value={},
                    resolved_at=datetime.now(timezone.utc),
                )
            ),
        ),
        patch(
            "agentflow_core.workers.background_execution.ConversationService.create_marker", new=AsyncMock()
        ) as create_marker,
        patch(
            "agentflow_core.workers.background_execution.ConversationService.update_marker", new=AsyncMock()
        ) as update_marker,
        patch(
            "agentflow_core.workers.background_execution.ConversationService.resolve_marker", new=AsyncMock()
        ) as resolve_marker,
    ):
        await _sync_background_interaction_marker(
            conversation_id="conv_test",
            root_call_id="root_1",
            job_id="job_1",
            role="sub-agent",
            event=event,
        )

    create_marker.assert_not_awaited()
    update_marker.assert_awaited_once()
    assert update_marker.await_args.kwargs["state"] == "active"
    assert update_marker.await_args.kwargs["value"]["request_id"] == "approval_1"
    assert update_marker.await_args.kwargs["value"]["escalated"] is True
    resolve_marker.assert_not_awaited()


async def test_queued_tool_is_rejected_by_policy_registered_after_tool_creation(mocked_worker_persistence):
    from agentflow_core.extensions import register_tool_runtime_policy
    from agentflow_core.extensions.contributions import extension_contribution_registry
    from agentflow_core.tools.tool import Tool

    calls = []

    def queued_tool() -> str:
        calls.append("executed")
        return "unexpected"

    tool = Tool(name="queued_policy_tool", description="fixture", func=queued_tool)
    runtime_snapshot = ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_tool_runtime_policy("test.worker", disabled_tools={tool.name})
        with (
            patch(
                "agentflow_core.workers.background_execution.mark_processing",
                new=AsyncMock(side_effect=make_batch_job_ownership),
            ),
            patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()),
            patch("agentflow_core.workers.background_execution.finalize_background_job", new=AsyncMock()) as finalize,
        ):
            await process_tool_job(
                job_id="queued-policy-job",
                tool_obj=tool,
                raw_args="{}",
                tool_call_id="queued-policy-call",
                tool_name=tool.name,
                conversation_id=None,
                message_id=None,
                parent_call_id="parent-call",
                root_call_id="parent-call",
                runtime_snapshot=runtime_snapshot,
            )
        assert calls == []
        finalize.assert_awaited_once()
        assert finalize.await_args.kwargs["success"] is False
        assert finalize.await_args.kwargs["background_result"]["error_type"] == "TOOL_DISABLED_BY_POLICY"
    finally:
        extension_contribution_registry.restore(snapshot)
