from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agentflow_core.artifacts.progress import (
    ARTIFACT_PROGRESS_CONTENT_TYPE,
    ARTIFACT_RESULT_DELTA_CONTENT_TYPE,
    ArtifactProgress,
    ArtifactResultDelta,
)
from agentflow_core.exceptions import FrameworkError
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import build_execution_part_id
from agentflow_core.live_content import TOOL_PROGRESS_CONTENT_TYPE, TOOL_RESULT_DELTA_CONTENT_TYPE
from agentflow_core.models.executable import Event, EventType
from agentflow_core.tools.progress import ToolProgress, ToolResultDelta, persist_live_stream_delta
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.streaming import AwaitableToolStream
from agentflow_core.tools.tool import Tool

pytestmark = [pytest.mark.asyncio]

_PART_ID = build_execution_part_id("conv_1", "tool_call_1")


@pytest.mark.parametrize(
    ("content_type", "expected_label"),
    [
        (TOOL_PROGRESS_CONTENT_TYPE, "progress"),
        (TOOL_RESULT_DELTA_CONTENT_TYPE, "result delta"),
        (ARTIFACT_PROGRESS_CONTENT_TYPE, "artifact progress"),
        (ARTIFACT_RESULT_DELTA_CONTENT_TYPE, "artifact result delta"),
    ],
)
async def test_persist_live_stream_delta_pins_update_payload_and_warning_label(
    content_type: str,
    expected_label: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"type": "caller_supplied", "phase": "running", "status": "Working"}
    update_progress = AsyncMock(return_value=object())
    warning = Mock()
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)
    monkeypatch.setattr("agentflow_core.tools.progress.logger.warning", warning)

    updated = await persist_live_stream_delta(
        payload,
        content_type=content_type,
        call_id="tool_call_1",
        conversation_id="conv_1",
        tool_name="streaming_tool",
    )

    assert updated is True
    assert update_progress.await_args_list[0].args == (
        _PART_ID,
        {"type": content_type, "phase": "running", "status": "Working"},
    )

    update_progress.reset_mock()
    update_progress.side_effect = RuntimeError("database unavailable")

    updated = await persist_live_stream_delta(
        payload,
        content_type=content_type,
        call_id="tool_call_1",
        conversation_id="conv_1",
        tool_name="streaming_tool",
    )

    assert updated is False
    warning.assert_called_once_with(
        f"Failed to persist live {expected_label} for tool 'streaming_tool'",
        event="tool.progress.persist_failed",
        data={
            "tool_name": "streaming_tool",
            "call_id": "tool_call_1",
            "conversation_id": "conv_1",
            "error": "database unavailable",
        },
        exc_info=True,
    )


async def test_tool_progress_async_generator_persists_without_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    async def streaming_tool() -> AsyncIterator[Any]:
        yield ToolProgress(phase="running", status="Working", items=["first"])
        yield {"status": "completed", "items": ["first", "second"]}

    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    tool = Tool(
        name="streaming_tool",
        description="Streams structured progress",
        func=streaming_tool,
        show_in_panel=False,
    )

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_call_1", conversation_id="conv_1"),
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    assert update_progress.await_count == 1
    assert update_progress.await_args_list[0].args == (
        _PART_ID,
        {"type": "tool_progress", "phase": "running", "status": "Working", "items": ["first"]},
    )
    progress_event = next(event for event in events if event.type == EventType.DELTA)
    assert progress_event.metadata.content_type == TOOL_PROGRESS_CONTENT_TYPE
    assert progress_event.metadata.show_in_panel is False
    assert progress_event.metadata.additional_data["live_output"] is True
    end_event = next(event for event in events if event.type == EventType.END)
    assert end_event.content["result"] == {"status": "completed", "items": ["first", "second"]}


async def test_tool_result_delta_async_generator_persists_without_progress_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def streaming_tool() -> AsyncIterator[Any]:
        yield ToolResultDelta(result_type="partial_text", text="hello")
        yield {"status": "completed", "text": "hello world"}

    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    tool = Tool(
        name="streaming_tool",
        description="Streams structured result deltas",
        func=streaming_tool,
        show_in_panel=False,
    )

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_call_1", conversation_id="conv_1"),
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    assert update_progress.await_count == 1
    assert update_progress.await_args_list[0].args == (
        _PART_ID,
        {"type": "tool_result_delta", "result_type": "partial_text", "text": "hello"},
    )
    delta_event = next(event for event in events if event.metadata.content_type == TOOL_RESULT_DELTA_CONTENT_TYPE)
    assert delta_event.content == {"type": "tool_result_delta", "result_type": "partial_text", "text": "hello"}


async def test_live_stream_deltas_are_not_aggregated_into_tool_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def streaming_tool() -> AsyncIterator[Any]:
        yield ToolProgress(phase="running", status="Working")
        yield ToolResultDelta(result_type="partial_text", text="partial")
        yield "final answer"

    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    tool = Tool(
        name="streaming_tool",
        description="Streams progress before returning text",
        func=streaming_tool,
        show_in_panel=False,
    )

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_call_1", conversation_id="conv_1"),
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    end_event = next(event for event in events if event.type == EventType.END)
    assert end_event.content["result"] == "final answer"


async def test_aggregate_deltas_ignores_live_payloads_before_terminal_result() -> None:
    tool = Tool(
        name="aggregate_live_payload_tool",
        description="Aggregates terminal chunks",
        func=lambda: "unused",
    )

    result = tool._aggregate_deltas(
        [
            ToolProgress(phase="running", status="Working").model_dump(),
            ToolResultDelta(result_type="partial_text", text="partial").model_dump(),
            {"status": "completed"},
        ]
    )

    assert result == {"status": "completed"}


async def test_aggregate_deltas_rejects_multiple_tool_terminal_chunks_after_live_payloads() -> None:
    tool = Tool(
        name="aggregate_multiple_terminal_payload_tool",
        description="Aggregates terminal chunks",
        func=lambda: "unused",
    )

    with pytest.raises(FrameworkError, match="multiple terminal result chunks"):
        tool._aggregate_deltas(
            [
                ToolProgress(phase="running", status="Working").model_dump(),
                {"status": "completed"},
                "extra terminal text",
            ]
        )


async def test_aggregate_deltas_rejects_only_live_payloads_without_terminal_result() -> None:
    tool = Tool(
        name="aggregate_only_live_payload_tool",
        description="Aggregates terminal chunks",
        func=lambda: "unused",
    )

    with pytest.raises(FrameworkError, match="only live stream chunks"):
        tool._aggregate_deltas([ToolProgress(phase="running", status="Working").model_dump()])


async def test_live_stream_deltas_do_not_hide_terminal_event_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def streaming_tool() -> AsyncIterator[Any]:
        yield ToolProgress(phase="running", status="Working")
        yield Event.end(call_id="tool_call_1", result="final answer")

    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    tool = Tool(
        name="streaming_tool",
        description="Streams progress before terminal event result",
        func=streaming_tool,
        show_in_panel=False,
    )

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_call_1", conversation_id="conv_1"),
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    end_event = events[-1]
    assert end_event.type == EventType.END
    assert end_event.content["result"] == "final answer"
    assert [event.type for event in events].count(EventType.END) == 1


async def test_live_progress_requires_terminal_non_live_result(monkeypatch: pytest.MonkeyPatch) -> None:
    async def streaming_tool() -> AsyncIterator[Any]:
        yield ToolProgress(phase="running", status="Still working")

    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    tool = Tool(
        name="streaming_tool",
        description="Streams progress without a final result",
        func=streaming_tool,
        show_in_panel=False,
    )

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_call_1", conversation_id="conv_1"),
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    assert update_progress.await_count == 1
    assert [event.type for event in events].count(EventType.END) == 0
    error_event = events[-1]
    assert error_event.type == EventType.ERROR
    assert error_event.content["error_type"] == "MISSING_TERMINAL_RESULT"


async def test_artifact_live_deltas_from_tool_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def streaming_tool() -> AsyncIterator[Any]:
        yield ArtifactProgress(
            artifact_id="art_1",
            artifact_type="account_summary",
            phase="synthesizing",
            status="Synthesizing",
        )
        yield ArtifactResultDelta(
            artifact_id="art_1",
            artifact_type="account_summary",
            conversation_id="conv_1",
            content={"summary": "Partial summary"},
        )
        yield {"status": "completed", "artifact_id": "art_1"}

    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    tool = Tool(
        name="artifact_streaming_tool",
        description="Streams artifact progress",
        func=streaming_tool,
        show_in_panel=False,
    )

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_call_1", conversation_id="conv_1"),
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    assert update_progress.await_count == 2
    assert update_progress.await_args_list[0].args == (
        _PART_ID,
        {
            "type": "artifact_progress",
            "artifact_id": "art_1",
            "artifact_type": "account_summary",
            "phase": "synthesizing",
            "status": "Synthesizing",
        },
    )
    assert update_progress.await_args_list[1].args == (
        _PART_ID,
        {
            "type": "artifact_result_delta",
            "artifact_id": "art_1",
            "artifact_type": "account_summary",
            "conversation_id": "conv_1",
            "content": {"summary": "Partial summary"},
        },
    )
    progress_event = next(event for event in events if event.metadata.content_type == ARTIFACT_PROGRESS_CONTENT_TYPE)
    delta_event = next(event for event in events if event.metadata.content_type == ARTIFACT_RESULT_DELTA_CONTENT_TYPE)
    assert progress_event.content["phase"] == "synthesizing"
    assert delta_event.content["content"] == {"summary": "Partial summary"}


async def test_awaitable_tool_stream_is_streamed_and_awaitable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stream() -> AsyncIterator[Any]:
        yield ToolProgress(phase="running", status="Working")
        yield {"status": "completed"}

    def streaming_tool() -> AwaitableToolStream:
        return AwaitableToolStream(stream)

    update_progress = AsyncMock(return_value=object())
    monkeypatch.setattr(ExecutionService, "update_execution_part_progress", update_progress)

    direct_result = await streaming_tool()
    assert direct_result == {"status": "completed"}

    tool = Tool(
        name="awaitable_streaming_tool",
        description="Streams via awaitable wrapper",
        func=streaming_tool,
        show_in_panel=False,
    )
    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_call_1", conversation_id="conv_1"),
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    assert update_progress.await_count == 1
    assert any(event.metadata.content_type == TOOL_PROGRESS_CONTENT_TYPE for event in events)
    end_event = next(event for event in events if event.type == EventType.END)
    assert end_event.content["result"] == {"status": "completed"}
