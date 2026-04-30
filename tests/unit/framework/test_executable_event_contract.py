from collections.abc import AsyncIterator

import pytest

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
async def test_non_stream_collection_includes_public_ui_metadata():
    async def _events():
        yield Event.delta(
            call_id="call_1",
            root_call_id="call_1",
            content={"value": 1},
            metadata=EventMetadata(content_type="dict", icon_color="blue", animation_type="pulse"),
            seq=0,
        )

    events = await collect_events_to_json(_events())

    assert events[0]["metadata"]["content_type"] == "json"
    assert events[0]["metadata"]["icon_color"] == "blue"
    assert events[0]["metadata"]["animation_type"] == "pulse"
