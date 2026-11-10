import json

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


class TextStreamingSubAgent(SubAgent):
    def __init__(self, name: str = "TextStreamer"):
        super().__init__(name=name, description="Streams text and ends", llm_config={"model": "openai/gpt-5.4"})

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        # Sub-agent emits its own deltas; verbose=True forwards them on the
        # sub-agent's call_id, verbose=False suppresses them at the parent.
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
    master = Agent(name="Master", description="Master for tests", llm_config={"model": "openai/gpt-5.4"})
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
        conversation_history=[],
    )

    events = []
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )
    async for ev in executor.execute(
        tool_calls=tool_calls,
        context=context,
        content="",
    ):
        events.append(ev)

    # There should be a sub-agent END with the tool_call's wrapper-shaped call_id
    end_events = [e for e in events if e.type == EventType.END]
    assert any(e.call_id == "call_123" for e in end_events), f"Sub-agent END missing: {events!r}"

    # The sub-agent executes under the tool_call id; no event should leak
    # under a separate "sub_agent_*" call_id (that would signal a new
    # fresh-id path sneaking back in).
    leaked = [e for e in events if isinstance(e.call_id, str) and e.call_id.startswith("sub_agent_")]
    assert len(leaked) == 0, f"Found leaked inner sub-agent events: {[(e.type, e.call_id) for e in leaked]}"


@pytest.mark.asyncio
async def test_sub_agent_wrapper_emits_deltas_on_wrapper_when_verbose_true():
    master = Agent(name="Master", description="Master for tests", llm_config={"model": "openai/gpt-5.4"})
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
        conversation_history=[],
    )

    events = []
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )
    async for ev in executor.execute(
        tool_calls=tool_calls,
        context=context,
        content="",
    ):
        events.append(ev)

    # Expect at least one DELTA on the sub-agent's tool_call id (the sub-agent
    # runs under that id, so its own streaming deltas propagate with that
    # call_id to the client).
    sub_agent_deltas = [e for e in events if e.type == EventType.DELTA and e.call_id == "call_wrapper_abc"]
    assert sub_agent_deltas, f"Sub-agent should emit DELTA events when verbose=true: {events!r}"
