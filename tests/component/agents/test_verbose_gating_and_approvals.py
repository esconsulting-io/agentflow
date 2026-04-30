import json

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.models.executable import (
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
)
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.kwargs_utils import build_call_id

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]


class ApprovalSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="ApprovalAgent", description="Emits approval events")

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        # Emit approval_required
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content={"id": "appr_1", "tool_name": "calc", "arguments": {"a": 1}},
            metadata=EventMetadata(content_type="approval"),
        )
        # Simulate approved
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
    main = Agent(name="Main", description="Main for tests")
    sub = ApprovalSubAgent()
    main.register_sub_agent(sub)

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
        tool_manager=main.tool_manager,
        memory_manager=main.memory_manager,
        agent_name=main.name,
    )
    async for ev in executor.execute(
        tool_calls=tool_calls,
        context=context,
        content="",
    ):
        events.append(ev)

    # Approval events should be present and re-parented to the parent container
    approval_events = [
        e
        for e in events
        if e.type
        in (
            EventType.APPROVAL_REQUIRED,
            EventType.APPROVAL_APPROVED,
            EventType.APPROVAL_DENIED,
            EventType.APPROVAL_TIMEOUT,
            EventType.APPROVAL_BYPASSED,
        )
    ]

    assert len(approval_events) >= 1, "Approval events should be surfaced even when verbose=false"
    assert all(e.call_id == context.call_id for e in approval_events), (
        "Approval events should attach to parent container when verbose=false"
    )


@pytest.mark.asyncio
async def test_interaction_persistence_uses_original_call_when_verbose_false(monkeypatch):
    main = Agent(name="Main", description="Main for tests")
    sub = ApprovalSubAgent()
    main.register_sub_agent(sub)

    captured: list[dict] = []

    async def fake_record_interaction_event(**kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_interaction_event",
        fake_record_interaction_event,
    )

    context = ExecutionContext(
        call_id=build_call_id("parent"),
        root_call_id="root_call",
        stream=True,
        verbose=False,
        conversation_id="c1",
        message_id="m1",
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=main.tool_manager,
        memory_manager=main.memory_manager,
        agent_name=main.name,
    )

    events = [
        event
        async for event in executor.execute(
            tool_calls=[
                {
                    "id": "call_approval",
                    "type": "function",
                    "function": {"name": "ApprovalAgent", "arguments": json.dumps({"message": "go"})},
                }
            ],
            context=context,
            content="",
        )
    ]
    await drain_background_tasks(timeout=1)

    approval_events = [event for event in events if event.type == EventType.APPROVAL_REQUIRED]
    assert approval_events[0].call_id == context.call_id
    assert captured
    assert captured[0]["call_id"] == "call_approval"
    assert captured[0]["parent_call_id"] == "call_approval"
