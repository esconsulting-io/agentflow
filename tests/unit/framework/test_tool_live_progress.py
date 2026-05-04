from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.models.executable import Event, EventType
from framework.services.execution_service import ExecutionService
from framework.tools.progress import (
    ARTIFACT_PROGRESS_CONTENT_TYPE,
    ARTIFACT_RESULT_DELTA_CONTENT_TYPE,
    TOOL_PROGRESS_CONTENT_TYPE,
    TOOL_RESULT_DELTA_CONTENT_TYPE,
    ArtifactProgress,
    ArtifactResultDelta,
    ToolProgress,
    ToolResultDelta,
    is_tool_progress_payload,
)
from framework.tools.streaming import AwaitableToolStream
from framework.tools.tool import Tool

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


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
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    assert update_progress.await_count == 1
    assert update_progress.await_args_list[0].args == (
        "tool_call_1",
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
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    assert update_progress.await_count == 1
    assert update_progress.await_args_list[0].args == (
        "tool_call_1",
        {"type": "tool_result_delta", "result_type": "partial_text", "text": "hello"},
    )
    delta_event = next(event for event in events if event.metadata.content_type == TOOL_RESULT_DELTA_CONTENT_TYPE)
    assert delta_event.content == {"type": "tool_result_delta", "result_type": "partial_text", "text": "hello"}
    assert is_tool_progress_payload(delta_event.content) is False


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
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    end_event = next(event for event in events if event.type == EventType.END)
    assert end_event.content["result"] == "final answer"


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
    assert error_event.content["error_type"] == "ToolExecutionError"
    assert error_event.content["error_info"]["error_type"] == "MISSING_TERMINAL_RESULT"


async def test_tool_progress_detection_is_exact() -> None:
    assert is_tool_progress_payload({"type": "tool_progress", "phase": "running"}) is True
    assert is_tool_progress_payload({"type": "search_web_progress", "phase": "running"}) is False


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
            summary="Partial summary",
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
            input="{}",
            call_id="tool_call_1",
            conversation_id="conv_1",
            stream=True,
        )
    ]

    assert update_progress.await_count == 2
    assert update_progress.await_args_list[0].args == (
        "tool_call_1",
        {
            "type": "artifact_progress",
            "artifact_id": "art_1",
            "artifact_type": "account_summary",
            "phase": "synthesizing",
            "status": "Synthesizing",
        },
    )
    assert update_progress.await_args_list[1].args == (
        "tool_call_1",
        {
            "type": "artifact_result_delta",
            "artifact_id": "art_1",
            "artifact_type": "account_summary",
            "summary": "Partial summary",
        },
    )
    progress_event = next(event for event in events if event.metadata.content_type == ARTIFACT_PROGRESS_CONTENT_TYPE)
    delta_event = next(event for event in events if event.metadata.content_type == ARTIFACT_RESULT_DELTA_CONTENT_TYPE)
    assert progress_event.content["phase"] == "synthesizing"
    assert delta_event.content["summary"] == "Partial summary"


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
