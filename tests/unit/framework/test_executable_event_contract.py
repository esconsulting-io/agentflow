import ast
import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from framework.models import executable as executable_module
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventMetadata, EventType, Executable, ExecutionContext
from framework.utils.event_collection import collect_events_to_json
from framework.utils.sse import event_to_base_dict

pytestmark = pytest.mark.unit


class _SimpleTool(Executable):
    _role = ExecutionType.TOOL

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=EventMetadata(content_type="reasoning", additional_data={"custom": "yes"}),
            seq=context.next_seq(),
        )


@pytest.mark.asyncio
async def test_executable_events_include_stable_identity_metadata():
    tool = _SimpleTool(name="contract_tool")

    events = [
        event
        async for event in tool.run(
            input="{}",
            stream=True,
            verbose=True,
            call_id="tool_contract",
        )
    ]

    end_event = next(event for event in events if event.type == EventType.END)
    delta_event = next(event for event in events if event.type == EventType.DELTA)
    assert delta_event.metadata is not None
    assert delta_event.metadata.content_type == "reasoning"
    assert delta_event.metadata.additional_data["custom"] == "yes"
    assert delta_event.metadata.additional_data["role"] == "tool"
    assert delta_event.metadata.additional_data["call_type"] == "tool"
    assert delta_event.metadata.additional_data["executable_type"] == "tool"
    assert delta_event.metadata.additional_data["executable_name"] == "contract_tool"

    assert end_event.metadata is not None
    assert end_event.metadata.additional_data["role"] == "tool"
    assert end_event.metadata.additional_data["call_type"] == "tool"
    assert end_event.metadata.additional_data["executable_type"] == "tool"
    assert end_event.metadata.additional_data["executable_name"] == "contract_tool"

    serialized = event_to_base_dict(end_event)
    assert serialized["metadata"]["role"] == "tool"
    assert serialized["metadata"]["call_type"] == "tool"
    assert serialized["metadata"]["executable_type"] == "tool"


@pytest.mark.asyncio
async def test_executable_setup_failure_closes_open_span_and_deregisters(monkeypatch):
    class _FakeSpanContext:
        def __enter__(self):
            span_events.append("enter")
            return object()

        def __exit__(self, *_exc_info):
            span_events.append("exit")
            return False

    async def _fake_register(call_id: str):
        registered_calls.append(call_id)
        return asyncio.Event()

    async def _fake_deregister(call_id: str):
        deregistered_calls.append(call_id)

    def _fake_start_span(*_args, **_kwargs):
        return _FakeSpanContext()

    def _raise_start_llmobs_span(*_args, **_kwargs):
        raise RuntimeError("llmobs boom")

    registered_calls: list[str] = []
    deregistered_calls: list[str] = []
    span_events: list[str] = []
    monkeypatch.setattr(executable_module, "register_call", _fake_register)
    monkeypatch.setattr(executable_module, "deregister_call", _fake_deregister)
    monkeypatch.setattr("framework.observability.tracing.start_span", _fake_start_span)
    monkeypatch.setattr("framework.observability.llmobs.start_llmobs_span", _raise_start_llmobs_span)

    tool = _SimpleTool(name="setup_cleanup_tool")
    events = tool.run(input="{}", stream=True, verbose=True, call_id="setup_cleanup")

    start_event = await anext(events)
    assert start_event.type == EventType.START

    with pytest.raises(RuntimeError, match="llmobs boom"):
        await anext(events)

    assert registered_calls == ["setup_cleanup"]
    assert deregistered_calls == ["setup_cleanup"]
    assert span_events == ["enter", "exit"]


@pytest.mark.asyncio
async def test_executable_llmobs_close_failure_does_not_block_end_event(monkeypatch):
    class _FakeSpanContext:
        def __enter__(self):
            return object()

        def __exit__(self, *_exc_info):
            return False

    class _CloseBoomHandle:
        span = object()

        def close(self):
            close_calls.append("close")
            raise RuntimeError("close boom")

    def _fake_start_span(*_args, **_kwargs):
        return _FakeSpanContext()

    def _fake_start_llmobs_span(*_args, **_kwargs):
        return _CloseBoomHandle()

    def _fake_annotate_llmobs_span(*_args, **_kwargs):
        annotate_calls.append("annotate")

    close_calls: list[str] = []
    annotate_calls: list[str] = []
    monkeypatch.setattr("framework.observability.tracing.start_span", _fake_start_span)
    monkeypatch.setattr("framework.observability.llmobs.start_llmobs_span", _fake_start_llmobs_span)
    monkeypatch.setattr("framework.observability.llmobs.annotate_llmobs_span", _fake_annotate_llmobs_span)

    tool = _SimpleTool(name="close_cleanup_tool")

    events = [event async for event in tool.run(input="{}", stream=True, verbose=True, call_id="close_cleanup")]

    assert close_calls == ["close"]
    assert annotate_calls == ["annotate"]
    assert events[-1].type == EventType.END
    assert events[-1].content["result"] is None


@pytest.mark.asyncio
async def test_non_stream_collection_includes_public_ui_metadata():
    async def _events():
        yield Event.delta(
            call_id="call_1",
            root_call_id="call_1",
            content={"value": 1},
            metadata=EventMetadata(content_type="dict", icon_color="blue", animation_type="pulse"),
            seq=0,
        )

    events = await collect_events_to_json(_events(), collection_error_policy="raise")

    assert events[0]["metadata"]["content_type"] == "json"
    assert events[0]["metadata"]["icon_color"] == "blue"
    assert events[0]["metadata"]["animation_type"] == "pulse"


@pytest.mark.asyncio
async def test_non_stream_collection_rejects_malformed_event_without_synthetic_error():
    async def _events():
        yield Event.delta(
            call_id="call_1",
            root_call_id="call_1",
            content="missing seq",
            seq=None,
        )

    with pytest.raises(ValueError, match="Event missing seq"):
        await collect_events_to_json(_events(), collection_error_policy="raise")


@pytest.mark.asyncio
async def test_non_stream_collection_can_capture_malformed_event_when_requested():
    async def _events():
        yield Event.delta(
            call_id="call_1",
            root_call_id="call_1",
            content="missing seq",
            seq=None,
        )

    events = await collect_events_to_json(_events(), collection_error_policy="capture")

    assert events == [
        {
            "type": "error",
            "content": {
                "error_message": "Event missing seq (call_id=call_1, type=delta)",
                "error_type": "ValueError",
            },
            "seq": 0,
        }
    ]


@pytest.mark.asyncio
async def test_capture_policy_drains_remaining_generator_items():
    consumed: list[str] = []

    async def _events():
        yield Event.delta(
            call_id="call_1",
            root_call_id="call_1",
            content="missing seq",
            seq=None,
        )
        consumed.append("continued")
        yield Event.delta(
            call_id="call_1",
            root_call_id="call_1",
            content="drained",
            seq=1,
        )
        consumed.append("finished")

    events = await collect_events_to_json(_events(), collection_error_policy="capture")

    assert events[0]["type"] == "error"
    assert consumed == ["continued", "finished"]


def test_execution_endpoint_collectors_fail_closed():
    endpoints_dir = Path(__file__).resolve().parents[3] / "app" / "endpoints"
    calls = [
        node
        for module in ("execution.py", "direct_runs.py")
        for node in ast.walk(ast.parse((endpoints_dir / module).read_text()))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "collect_events_to_json"
    ]

    # The chat / direct-tool / direct-sub-agent non-stream tails share one
    # collector (``_execute_non_stream_run``), so a single fail-closed call site
    # covers all three surfaces.
    assert len(calls) == 1
    for call in calls:
        matching_keywords = [keyword for keyword in call.keywords if keyword.arg == "collection_error_policy"]
        assert len(matching_keywords) == 1
        error_policy = matching_keywords[0].value
        assert isinstance(error_policy, ast.Constant)
        assert error_policy.value == "raise"
