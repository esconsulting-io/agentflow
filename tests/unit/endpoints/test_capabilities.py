import pytest

from app.endpoints import capabilities
from framework.models.executable import Event, EventMetadata, EventType

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_collect_capability_result_uses_end_result_instead_of_reasoning_delta():
    async def events():
        yield Event.delta(
            call_id="call",
            content="I should think through this.",
            metadata=EventMetadata(content_type="reasoning"),
        )
        yield Event.delta(call_id="call", content="visible fallback should not win")
        yield Event.end(call_id="call", result="Final answer")

    result = await capabilities._collect_capability_result(events())

    assert result == "Final answer"


@pytest.mark.asyncio
async def test_collect_capability_result_fallback_deltas_exclude_reasoning():
    async def events():
        yield Event.delta(
            call_id="call",
            content="I should think through this.",
            metadata=EventMetadata(content_type="reasoning"),
        )
        yield Event.delta(call_id="call", content="Visible answer")

    result = await capabilities._collect_capability_result(events())

    assert result == "Visible answer"


@pytest.mark.asyncio
async def test_collect_capability_result_ignores_non_delta_result_payloads():
    async def events():
        yield Event(type=EventType.START, call_id="call", content={"result": "not a capability result"})
        yield Event.end(call_id="call", result="Final answer")

    result = await capabilities._collect_capability_result(events())

    assert result == "Final answer"
