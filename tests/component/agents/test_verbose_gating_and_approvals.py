import json

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.models.executable import (
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
)
from framework.utils.kwargs_utils import build_call_id


class ApprovalSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="ApprovalAgent", description="Emits approval events")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        # Emit approval_required
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content={"id": "appr_1", "tool_name": "calc", "arguments": {"a": 1}},
            metadata=EventMetadata(content_type="approval"),
        )
        # Simulate pending/approved
        yield Event(
            type=EventType.APPROVAL_PENDING,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content={"id": "appr_1"},
            metadata=EventMetadata(content_type="approval"),
        )
        yield Event(
            type=EventType.APPROVAL_APPROVED,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content={"id": "appr_1", "approver": "tester"},
            metadata=EventMetadata(content_type="approval"),
        )


@pytest.mark.asyncio
async def test_approval_events_visible_when_verbose_false():
    master = Agent(name="Master", description="Master for tests")
    sub = ApprovalSubAgent()
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "call_approval",
            "type": "function",
            "function": {
                "name": "ApprovalAgent",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("parent"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=False,  # hide tool/sub-agent containers
        conversation_id="c1",
        message_id="m1",
        conversation_history=[],
    )

    events = []
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        sub_agents=master._sub_agents,  # scoped to this test master agent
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

    # Approval events should be present and re-parented to the parent container
    approval_events = [
        e
        for e in events
        if e.type
        in (
            EventType.APPROVAL_REQUIRED,
            EventType.APPROVAL_PENDING,
            EventType.APPROVAL_APPROVED,
            EventType.APPROVAL_DENIED,
            EventType.APPROVAL_TIMEOUT,
            EventType.APPROVAL_BYPASSED,
        )
    ]

    assert len(approval_events) >= 1, "Approval events should be surfaced even when verbose=false"
    assert all(
        e.call_id == context.call_id for e in approval_events
    ), "Approval events should attach to parent container when verbose=false"
