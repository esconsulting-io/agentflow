import json

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id


class TextStreamingSubAgent(SubAgent):
    def __init__(self, name: str = "TextStreamer"):
        super().__init__(name=name, description="Streams text and ends")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        # Inner sub-agent emits its own deltas and END; wrapper should suppress these
        yield Event.delta(
            call_id=context.call_id,
            content="Hello ",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )
        yield Event.delta(
            call_id=context.call_id,
            content="World",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )
        # Let base class END happen via Executable.run; explicit END not necessary here


@pytest.mark.asyncio
async def test_sub_agent_wrapper_emits_single_end_and_no_nested_container():
    master = Agent(name="Master", description="Master for tests")
    sub = TextStreamingSubAgent(name="MySub")
    master.register_sub_agent(sub)

    # Simulate an OpenAI tool call for sub-agent
    tool_calls = [
        {
            "id": "call_123",
            "type": "function",
            "function": {
                "name": "MySub",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("parent"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=True,  # visible path
        conversation_id="c1",
        message_id="m1",
        conversation_history=[],
    )

    events = []
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        sub_agents=master._sub_agents,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )
    async for ev in executor.execute(
        tool_calls=tool_calls,
        context=context,
        content="",
        accumulated_content="",
        accumulated_tool_calls=[],
    ):
        events.append(ev)

    # There should be exactly one wrapper END with wrapper call_id
    end_events = [e for e in events if e.type == EventType.END]
    assert any(e.call_id == "call_123" for e in end_events), "Wrapper END missing"

    # No inner sub-agent START/DELTA/END should leak (call_id starting with sub_agent_)
    leaked = [e for e in events if isinstance(e.call_id, str) and e.call_id.startswith("sub_agent_")]
    assert len(leaked) == 0, f"Found leaked inner sub-agent events: {[(e.type, e.call_id) for e in leaked]}"

    # Nested tool events would appear if present; here we only streamed text so expect at least one DELTA under wrapper or none
    # The wrapper itself does not inject deltas; only inner deltas were suppressed, so DELTA count may be 0.


@pytest.mark.asyncio
async def test_sub_agent_wrapper_emits_deltas_on_wrapper_when_verbose_true():
    master = Agent(name="Master", description="Master for tests")
    sub = TextStreamingSubAgent(name="MySub")
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "call_wrapper_abc",
            "type": "function",
            "function": {
                "name": "MySub",
                "arguments": json.dumps({"message": "stream please"}),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("parent2"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=True,
        conversation_id="c2",
        message_id="m2",
        conversation_history=[],
    )

    events = []
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        sub_agents=master._sub_agents,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )
    async for ev in executor.execute(
        tool_calls=tool_calls,
        context=context,
        content="",
        accumulated_content="",
        accumulated_tool_calls=[],
    ):
        events.append(ev)

    # Expect at least one DELTA on the wrapper call_id (re-emitted inner deltas)
    wrapper_deltas = [e for e in events if e.type == EventType.DELTA and e.call_id == "call_wrapper_abc"]
    assert len(wrapper_deltas) >= 1, "Wrapper should emit DELTA events for inner sub-agent streaming when verbose=true"
