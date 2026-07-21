from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.batch.processor import (
    _resolve_scheduled_sleep_origin,
    _trigger_scheduled_sleep_follow_up,
    _trigger_sub_agent_scheduled_sleep_follow_up,
)


@pytest.mark.asyncio
async def test_trigger_scheduled_sleep_follow_up_routes_root_origin_to_agent_follow_up():
    with (
        patch(
            "framework.batch.processor._resolve_scheduled_sleep_origin",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.batch.processor._trigger_agent_background_follow_up",
            new=AsyncMock(),
        ) as trigger_agent_mock,
        patch(
            "framework.batch.processor._trigger_sub_agent_scheduled_sleep_follow_up",
            new=AsyncMock(),
        ) as trigger_sub_agent_mock,
    ):
        await _trigger_scheduled_sleep_follow_up(
            job_id="wake_123",
            conversation_id="conv_123",
            tool_call_id="call_123",
            scheduled_seconds=120,
            elapsed_seconds=130,
            note="follow up",
            follow_up_prompt="[2 minutes elapsed]\nfollow up",
            trigger_display="2 minutes elapsed",
        )

    trigger_sub_agent_mock.assert_not_awaited()
    trigger_kwargs = trigger_agent_mock.await_args.kwargs
    assert trigger_kwargs["job_id"] == "wake_123"
    assert trigger_kwargs["conversation_id"] == "conv_123"
    assert trigger_kwargs["role"] == "sleep"
    assert trigger_kwargs["tool_name"] == "sleep"
    assert trigger_kwargs["tool_call_id"] == "call_123"
    assert trigger_kwargs["success"] is True
    assert trigger_kwargs["result"]["status"] == "sleep_elapsed"
    assert trigger_kwargs["result"]["scheduled_seconds"] == 120
    assert trigger_kwargs["result"]["elapsed_seconds"] == 130
    assert trigger_kwargs["result"]["note"] == "follow up"
    assert trigger_kwargs["trigger_type"] == "scheduled_sleep"
    assert trigger_kwargs["trigger_display"] == "2 minutes elapsed"
    assert trigger_kwargs["follow_up_prompt"] == "[2 minutes elapsed]\nfollow up"


@pytest.mark.asyncio
async def test_trigger_scheduled_sleep_follow_up_routes_sub_agent_origin():
    with (
        patch(
            "framework.batch.processor._resolve_scheduled_sleep_origin",
            new=AsyncMock(return_value="RecordsAgent"),
        ),
        patch(
            "framework.batch.processor._trigger_agent_background_follow_up",
            new=AsyncMock(),
        ) as trigger_agent_mock,
        patch(
            "framework.batch.processor._trigger_sub_agent_scheduled_sleep_follow_up",
            new=AsyncMock(),
        ) as trigger_sub_agent_mock,
    ):
        await _trigger_scheduled_sleep_follow_up(
            job_id="wake_456",
            conversation_id="conv_456",
            tool_call_id="call_456",
            scheduled_seconds=60,
            elapsed_seconds=65,
            note="resume sub-agent",
            follow_up_prompt="[1 minute elapsed]\nresume sub-agent",
            trigger_display="1 minute elapsed",
        )

    trigger_agent_mock.assert_not_awaited()
    trigger_sub_kwargs = trigger_sub_agent_mock.await_args.kwargs
    assert trigger_sub_kwargs["job_id"] == "wake_456"
    assert trigger_sub_kwargs["conversation_id"] == "conv_456"
    assert trigger_sub_kwargs["tool_call_id"] == "call_456"
    assert trigger_sub_kwargs["sub_agent_name"] == "RecordsAgent"
    assert trigger_sub_kwargs["follow_up_prompt"] == "[1 minute elapsed]\nresume sub-agent"
    assert trigger_sub_kwargs["trigger_display"] == "1 minute elapsed"


class _FakeSubAgent:
    async def run(self, **_kwargs):  # type: ignore[override]
        if False:
            yield None


class _FakeMainAgent:
    def __init__(self) -> None:
        self.sub_agents = {"RecordsAgent": _FakeSubAgent()}

    def list_sub_agents(self) -> list[str]:
        return list(self.sub_agents.keys())


@pytest.mark.asyncio
async def test_resolve_scheduled_sleep_origin_detects_root_agent_origin():
    tool_call_id = "call_sleep_1"
    parent_call_id = "agent_call_1"
    fake_db = SimpleNamespace(
        get_parts_by_call_id=AsyncMock(
            side_effect=[
                [
                    SimpleNamespace(
                        id=tool_call_id,
                        conversation_id="conv_root",
                        parent_call_id=parent_call_id,
                    )
                ],
                # Root agent call has no marker row where part_id == call_id.
                [SimpleNamespace(id="seg_abc", conversation_id="conv_root", part_type="agent_text")],
            ]
        )
    )
    with patch("framework.batch.processor.get_database", new=AsyncMock(return_value=fake_db)):
        sub_agent_name = await _resolve_scheduled_sleep_origin(
            conversation_id="conv_root",
            tool_call_id=tool_call_id,
        )

    assert sub_agent_name is None


@pytest.mark.asyncio
async def test_resolve_scheduled_sleep_origin_detects_sub_agent_origin():
    tool_call_id = "call_sleep_2"
    parent_call_id = "sub_agent_call_2"
    fake_db = SimpleNamespace(
        get_parts_by_call_id=AsyncMock(
            side_effect=[
                [
                    SimpleNamespace(
                        id=tool_call_id,
                        conversation_id="conv_sub",
                        parent_call_id=parent_call_id,
                    )
                ],
                [
                    SimpleNamespace(
                        id=parent_call_id,
                        conversation_id="conv_sub",
                        part_type="sub_agent_request",
                        tool_name="RecordsAgent",
                    )
                ],
            ]
        )
    )
    with patch("framework.batch.processor.get_database", new=AsyncMock(return_value=fake_db)):
        sub_agent_name = await _resolve_scheduled_sleep_origin(
            conversation_id="conv_sub",
            tool_call_id=tool_call_id,
        )

    assert sub_agent_name == "RecordsAgent"


@pytest.mark.asyncio
async def test_trigger_sub_agent_scheduled_sleep_follow_up_persists_background_message():
    fake_main_agent = _FakeMainAgent()
    marker = (
        '<artifact-marker type="html_canvas" id="art_canvas_1" '
        'stream_status="complete" has_renderable_payload="true" />'
    )
    sub_agent_response = f"sub-agent awake response {marker}"

    with (
        patch(
            "framework.batch.processor.ConversationService.get_conversation",
            new=AsyncMock(return_value=SimpleNamespace(agent_id="agent_main")),
        ),
        patch(
            "framework.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=fake_main_agent),
        ),
        patch(
            "framework.batch.processor.ConversationService.reserve_conversation_part_seq_block",
            new=AsyncMock(side_effect=[10, 20]),
        ),
        patch(
            "framework.batch.processor.ExecutionService.start_execution_part",
            new=AsyncMock(),
        ) as start_part_mock,
        patch(
            "framework.batch.processor.ExecutionService.record_delegated_query",
            new=AsyncMock(return_value=SimpleNamespace(id="dq_123")),
        ),
        patch(
            "framework.batch.processor.get_sub_agent_scoped_history_cached",
            new=AsyncMock(return_value=([], [])),
        ),
        patch(
            "framework.batch.processor._consume_background_runner_events",
            new=AsyncMock(return_value=(sub_agent_response, "completed")),
        ),
        patch(
            "framework.batch.processor.ExecutionService.complete_execution_part",
            new=AsyncMock(),
        ) as complete_part_mock,
        patch(
            "framework.batch.processor.ExecutionService.record_agent_text_segment",
            new=AsyncMock(),
        ) as record_text_mock,
    ):
        await _trigger_sub_agent_scheduled_sleep_follow_up(
            job_id="wake_789",
            conversation_id="conv_789",
            tool_call_id="call_789",
            sub_agent_name="RecordsAgent",
            follow_up_prompt="[2 minutes elapsed]\nresume work",
            trigger_display="2 minutes elapsed",
        )

    start_kwargs = start_part_mock.await_args.kwargs
    assert start_kwargs["part_type"] == "sub_agent_request"
    assert start_kwargs["tool_name"] == "RecordsAgent"
    complete_part_mock.assert_awaited_once()
    assert complete_part_mock.await_args.kwargs["seq"] == 20
    assert complete_part_mock.await_args.kwargs["output_data"] == {
        "artifact_ids": ["art_canvas_1"],
        "result": "sub-agent awake response ",
    }

    text_kwargs = record_text_mock.await_args.kwargs
    assert text_kwargs["content"] == sub_agent_response
    assert text_kwargs["seq"] == 21
    assert text_kwargs["extra_metadata"]["background"] is True
    assert text_kwargs["extra_metadata"]["sub_agent_name"] == "RecordsAgent"
