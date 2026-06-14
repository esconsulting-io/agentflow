import json

import pytest

from framework.agents.agent import Agent
from framework.agents.conversation_memory import MemoryConfig
from framework.agents.message_seq import message_seq
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.models.executable import Event, EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]


class EchoSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="Echo", description="Echo message")

    async def _do(self, input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        yield Event.delta(
            call_id=context.call_id,
            content=f"echo:{input}",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class CapturingMemoryManager:
    def __init__(self):
        self.calls: list[dict[str, object]] = []
        self.config = MemoryConfig()

    async def manage_conversation_history(
        self,
        history,
        *,
        conversation_id=None,
        persist_checkpoint=True,
        force_refresh_summary=False,
        allow_background_cold_start=False,
        summarize_even_if_under_limit=False,
        allow_background_checkpoint_refresh=True,
        parent_call_id=None,
        root_call_id=None,
        active_model=None,
        trigger_reason=None,
        **_kwargs,
    ):
        self.calls.append(
            {
                "history_len": len(history),
                "conversation_id": conversation_id,
                "seqs": [message_seq(m) for m in history],
                "persist_checkpoint": persist_checkpoint,
                "force_refresh_summary": force_refresh_summary,
                "trigger_reason": trigger_reason,
            }
        )
        return history


@pytest.mark.asyncio
async def test_verbose_false_hides_events_but_updates_history():
    master = Agent(name="Master", description="Master for tests")
    sub = EchoSubAgent()
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "call_echo",
            "type": "function",
            "function": {
                "name": "Echo",
                "arguments": json.dumps({"message": "abc"}),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("parent"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=False,
        conversation_id="c1",
        message_id="m1",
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

    # With verbose=false, we should not see tool/sub-agent START/DELTA/END
    assert all(
        e.type not in (EventType.START, EventType.DELTA, EventType.END) or e.call_id == context.call_id for e in events
    )

    # Conversation history should contain a TOOL message entry for the tool call
    tool_msgs = [m for m in context.conversation_history if m.get("role") == "tool"]
    assert len(tool_msgs) == 1, "Conversation history should record tool result"


@pytest.mark.asyncio
async def test_tool_executor_passes_history_seqs_to_memory_manager():
    master = Agent(name="Master", description="Master for tests")
    sub = EchoSubAgent()
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "call_echo",
            "type": "function",
            "function": {
                "name": "Echo",
                "arguments": json.dumps({"message": "abc"}),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("parent"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=False,
        conversation_id="c1",
        message_id="m1",
        conversation_history=[],
    )

    memory_manager = CapturingMemoryManager()
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=memory_manager,  # type: ignore[arg-type]
        agent_name=master.name,
    )

    async for _ in executor.execute(
        tool_calls=tool_calls,
        context=context,
        content="",
    ):
        pass

    assert len(memory_manager.calls) == 1
    call = memory_manager.calls[0]
    assert call["conversation_id"] == "c1"
    # Each history message carries its own ``_seq`` (one entry per message).
    assert isinstance(call["seqs"], list)
    assert len(call["seqs"]) == call["history_len"]
