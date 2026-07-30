import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.context.tool_context import clear_context
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import EventType, ExecutionContext
from framework.services.approval_manager import get_approval_manager
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.approval_artifacts import install_approval_artifact_store
from tests.utils.mock_services import MockLLMService

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]


@pytest.fixture
def _approval_runtime(monkeypatch: pytest.MonkeyPatch):
    install_approval_artifact_store(monkeypatch)
    get_approval_manager.cache_clear()
    user_id = canonical_test_user_id("nested-approval")
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=user_id,
    )
    try:
        yield user_id
    finally:
        clear_context()
        get_approval_manager.cache_clear()


def _approval_sub_agent() -> tuple[SubAgent, list[bool], str]:
    nested_tool_name = "restricted_nested_action"
    nested_tool_call_id = build_call_id("nested_tool")
    llm_service = MockLLMService(
        responses=[None, "Nested action completed."],
        tool_calls_responses=[
            [
                SimpleNamespace(
                    id=nested_tool_call_id,
                    function=SimpleNamespace(name=nested_tool_name, arguments=json.dumps({})),
                )
            ],
            [],
        ],
    )
    sub_agent = SubAgent(
        name="ApprovalAgent",
        description="Runs an approval-gated action",
        llm_service=llm_service,
        enable_reflection=False,
        max_turns=2,
    )
    executions: list[bool] = []

    async def restricted_nested_action() -> dict[str, bool]:
        executions.append(True)
        return {"executed": True}

    sub_agent.register_tool(
        Tool(
            name=nested_tool_name,
            description="Run the nested action",
            func=restricted_nested_action,
            approval_config=ApprovalConfig(enabled=True, timeout_seconds=30),
        )
    )
    return sub_agent, executions, nested_tool_call_id


def _isolate_unrelated_sub_agent_dependencies(monkeypatch):
    async def _reserve_child_seq_block(self, context):  # noqa: ANN001, ARG001
        delegated_query_seq = context.next_seq()
        return delegated_query_seq, context.seq_counter

    async def _persist_sub_agent_setup(self, **_kwargs):  # noqa: ANN001
        return True, []

    async def _noop_async(*_args, **_kwargs):
        return None

    monkeypatch.setattr(ToolExecutor, "_reserve_child_seq_block", _reserve_child_seq_block)
    monkeypatch.setattr(ToolExecutor, "_persist_sub_agent_setup", _persist_sub_agent_setup)
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.record_agent_text_segment",
        _noop_async,
    )
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.log_execution_metrics",
        _noop_async,
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        _noop_async,
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", _noop_async)


@pytest.mark.asyncio
@pytest.mark.parametrize("verbose", [False, True], ids=["quiet", "verbose"])
async def test_nested_approval_events_are_visible_and_persist_once(
    monkeypatch: pytest.MonkeyPatch,
    _approval_runtime: str,
    verbose: bool,
):
    _isolate_unrelated_sub_agent_dependencies(monkeypatch)

    main = Agent(name="Main", description="Main for tests")
    sub, executions, nested_tool_call_id = _approval_sub_agent()
    main.register_sub_agent(sub)

    captured: list[dict] = []
    approval_persisted = asyncio.Event()

    async def fake_record_interaction_event(**kwargs):
        captured.append(kwargs)
        if kwargs["event_type"] == "approval_approved":
            approval_persisted.set()

    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_interaction_event",
        fake_record_interaction_event,
    )

    root_call_id = build_call_id("parent")
    context = ExecutionContext(
        call_id=root_call_id,
        root_call_id=root_call_id,
        stream=True,
        verbose=verbose,
        conversation_id=str(uuid4()),
        message_id=str(uuid4()),
        user_id=_approval_runtime,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=main.tool_manager,
        memory_manager=main.memory_manager,
        agent_name=main.name,
    )

    events = []
    async for event in executor.execute(
        tool_calls=[
            {
                "id": build_call_id("sub_agent"),
                "type": "function",
                "function": {"name": "ApprovalAgent", "arguments": json.dumps({"message": "go"})},
            }
        ],
        context=context,
        content="",
        request_context=RuntimeContext(context_snapshots={sub.name: None}),
    ):
        events.append(event)
        if event.type is EventType.APPROVAL_REQUIRED:
            await get_approval_manager().respond_to_approval(
                event.content["id"],
                status=ApprovalStatus.APPROVED,
                approver_id=_approval_runtime,
            )
    await asyncio.wait_for(approval_persisted.wait(), timeout=1)

    approval_events = [
        event
        for event in events
        if event.type
        in (
            EventType.APPROVAL_REQUIRED,
            EventType.APPROVAL_APPROVED,
        )
    ]
    assert [event.type for event in approval_events] == [
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_APPROVED,
    ]
    expected_call_id = nested_tool_call_id if verbose else context.call_id
    assert all(event.call_id == expected_call_id for event in approval_events)
    assert executions == [True]
    approval_persist_calls = sorted(
        (call for call in captured if call["event_type"].startswith("approval_")),
        key=lambda call: call["seq"],
    )
    assert [call["event_type"] for call in approval_persist_calls] == [
        "approval_required",
        "approval_approved",
    ]
    assert all(call["call_id"] == expected_call_id for call in approval_persist_calls)
    assert all(call["parent_call_id"] == expected_call_id for call in approval_persist_calls)
    assert all(call["root_call_id"] == context.root_call_id for call in approval_persist_calls)
