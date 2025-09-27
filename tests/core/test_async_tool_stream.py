import asyncio

import pytest

from framework.models.executable import EventType
from framework.tools.tool import Tool

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.medium, pytest.mark.streaming]


async def _gen_steps(steps: int = 3):
    """Example async generator that yields step dicts."""
    for i in range(steps):
        yield {"step": i}


def async_tool_func(steps: int = 3):
    """Tool function that returns an async generator."""
    return _gen_steps(steps)


def test_async_generator_tool_stream():
    """Tool returning async generator should stream each yielded chunk as DELTA events."""
    tool = Tool(
        name="async_stream_tool",
        description="Test async generator",
        func=async_tool_func,
    )

    async def collect_events():
        events = []
        async for ev in tool.run(input="{}", stream=True, verbose=True):
            events.append(ev)
        return events

    events = asyncio.run(collect_events())

    # Expect 1 START, 3 DELTA, 1 END
    delta_events = [e for e in events if e.type == EventType.DELTA]

    assert any(e.type == EventType.START for e in events)
    assert len(delta_events) == 3
    # Check content of first delta
    assert delta_events[0].content == {"step": 0}
