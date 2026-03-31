from unittest.mock import AsyncMock, patch

import pytest

from framework.batch.processor import process_tool_job
from framework.models.executable import Event, EventType


class ApprovalThenSuccessTool:
    async def run(self, **kwargs):  # type: ignore[override]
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


@pytest.mark.asyncio
async def test_process_tool_job_persists_approval_and_completion_segments():
    tool = ApprovalThenSuccessTool()
    seq_counter = {"value": 10}

    async def _reserve_seq_block(_conversation_id: str, block_size: int = 1):
        start = seq_counter["value"]
        seq_counter["value"] += block_size
        return start

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock()),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.mark_completed", new=AsyncMock()),
        patch("framework.batch.processor.mark_failed", new=AsyncMock()),
        patch("framework.batch.processor.ExecutionService.complete_execution_part", new=AsyncMock()),
        patch("framework.batch.processor.ExecutionService.record_text_segment", new=AsyncMock()) as record_text_segment,
        patch(
            "framework.batch.processor.ConversationService.reserve_seq_block",
            new=AsyncMock(side_effect=_reserve_seq_block),
        ),
        patch("framework.batch.processor._trigger_agent_background_followup", new=AsyncMock()) as trigger_followup,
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
            request_context=None,
        )

    calls = record_text_segment.await_args_list
    assert calls, "Expected approval/completion timeline persistence calls"
    has_approval_segment = any(
        (kwargs.get("extra_metadata") or {}).get("interaction_event_type") == "approval_required" for _, kwargs in calls
    )
    assert has_approval_segment, "Expected persisted approval_required segment for background tool"
    trigger_followup.assert_awaited_once()
