import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventMetadata, EventType, Executable
from framework.tools.progress import TOOL_PROGRESS_CONTENT_TYPE


class _CancellableAgent(Executable):
    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.delta(call_id=context.call_id, content="partial")


class _RootErrorAgent(Executable):
    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.error(
            call_id=context.call_id,
            root_call_id=context.root_call_id,
            error_message="root blew up",
            error_type="RuntimeError",
        )


class _NestedLiveAgent(Executable):
    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.start(
            call_id="tool_call_1",
            name="progress_tool",
            input={},
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            role=ExecutionType.TOOL,
        )
        yield Event.delta(
            call_id="tool_call_1",
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            content={"type": "tool_progress", "phase": "working", "status": "Working"},
            metadata=EventMetadata(content_type=TOOL_PROGRESS_CONTENT_TYPE, additional_data={"live_output": True}),
        )
        yield Event.delta(call_id=context.call_id, root_call_id=context.root_call_id, content="done")


@pytest.mark.asyncio
async def test_root_agent_cancellation_persists_cancelled_segment():
    exe = _CancellableAgent(name="cancel-test-agent")
    token = asyncio.Event()
    token.set()

    with (
        patch(
            "framework.services.execution_service.ExecutionService.record_agent_text_segment",
            new=AsyncMock(),
        ) as record_agent_text_segment,
        patch(
            "framework.services.execution_service.ExecutionService.log_execution_metrics",
            new=AsyncMock(),
        ),
        patch(
            "framework.services.conversation_service.ConversationService.clear_last_response_id",
            new=AsyncMock(),
        ),
    ):
        events = []
        async for event in exe.run(
            "hello",
            conversation_id="conv_cancel_1",
            parent_call_id=None,
            cancellation_token=token,
        ):
            events.append(event)

    assert any(e.type == "error" for e in events)
    record_agent_text_segment.assert_awaited_once()
    kwargs = record_agent_text_segment.await_args.kwargs
    assert kwargs["conversation_id"] == "conv_cancel_1"
    assert kwargs["status"] == "cancelled"
    assert kwargs["content"] == ""


@pytest.mark.asyncio
async def test_root_error_event_emits_no_success_end():
    exe = _RootErrorAgent(name="root-error-agent")

    with patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()):
        events = [event async for event in exe.run("hello", call_id="root_call", stream=True)]

    assert any(event.type == EventType.ERROR and event.call_id == "root_call" for event in events)
    assert not any(event.type == EventType.END and event.call_id == "root_call" for event in events)


@pytest.mark.asyncio
async def test_non_verbose_root_run_streams_nested_live_output_only():
    exe = _NestedLiveAgent(name="nested-live-agent")

    with patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()):
        events = [event async for event in exe.run("hello", call_id="root_call", stream=True, verbose=False)]

    assert not any(event.type == EventType.START and event.call_id == "tool_call_1" for event in events)
    progress = [
        event
        for event in events
        if event.type == EventType.DELTA and event.call_id == "tool_call_1" and event.content["phase"] == "working"
    ]
    assert len(progress) == 1
