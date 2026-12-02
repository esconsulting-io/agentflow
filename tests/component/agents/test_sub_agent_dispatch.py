"""Production-shaped sub-agent dispatch regressions."""

from __future__ import annotations

import contextlib
import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel, ConfigDict
import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.history_rebuilder import tool_call_from_request_part
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.context.tool_context import clear_context, get_agent_id
from framework.database.connection import tenant_context
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.llm.reasoning import ReasoningConfig
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.services.agent_chat_error_classifier import classify_agent_chat_error
from framework.services.agent_relationship_authority_service import (
    ActiveSubAgentRelationship,
    require_active_sub_agent_relationships,
)
from framework.services.agent_tool_assignment_service import (
    AgentToolAuthorityError,
    require_active_agent_tools,
)
from framework.services.approval_manager import get_approval_manager
from framework.services.runtime_resource_catalog import RuntimeResourceCatalog
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.mock_services import MockLLMService


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


@pytest.fixture(autouse=True)
def _reserve_child_seq_block():
    """ToolExecutor reserves a disjoint child seq block per sub-agent dispatch.

    Hand out distinct, increasing block starts without a database so the
    dispatch tests (which don't run against Postgres) stay offline.
    """
    counter = {"next": 500_000}

    async def _reserve(_conversation_id, block_size=None):
        start = counter["next"]
        counter["next"] += 100_000
        return start

    with patch(
        "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
        side_effect=_reserve,
    ):
        yield


class _EchoSubAgent(SubAgent):
    def __init__(self, name: str = "Echo"):
        super().__init__(name=name, description="Echoes back the message for tests")

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        yield Event.delta(
            call_id=context.call_id,
            content="ack",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class _ReasoningEchoSubAgent(SubAgent):
    def __init__(self, name: str = "ReasoningEcho"):
        super().__init__(name=name, description="Emits reasoning and a visible answer")

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        base_metadata = context.metadata or EventMetadata()
        yield Event.delta(
            call_id=context.call_id,
            content="private reasoning",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=base_metadata.with_content_type("reasoning"),
        )
        yield Event.delta(
            call_id=context.call_id,
            content="ack",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class _CaptureRunKwargsSubAgent(SubAgent):
    def __init__(self, name: str = "CaptureRunKwargs"):
        super().__init__(name=name, description="Captures run kwargs for executor precedence tests")
        self.run_kwargs: dict[str, object] = {}

    async def run(self, input: str, **kwargs):  # type: ignore[override]
        self.run_kwargs = kwargs
        yield Event.delta(
            call_id=str(kwargs["call_id"]),
            content=input,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
        )
        yield Event.end(
            call_id=str(kwargs["call_id"]),
            result=input,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
        )


class _ContextCapturingToolSubAgent(SubAgent):
    seen_do_agent_id: str | None = None
    seen_tool_agent_id: str | None = None

    def __init__(self, name: str = "ContextCapturingSub"):
        super().__init__(name=name, description="Captures agent context in a sub-agent wrapper and child tool")
        self.config.id = "child-agent-id"
        self._db_agent_id = "child-agent-id"
        self.register_tool(
            Tool(
                name="capture_child_agent_context",
                description="Capture the current agent id",
                func=self._capture_tool_context,
            )
        )

    async def _capture_tool_context(self) -> str:
        type(self).seen_tool_agent_id = get_agent_id()
        return type(self).seen_tool_agent_id or "<missing>"

    async def _do(self, _input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        type(self).seen_do_agent_id = get_agent_id()
        executor = ToolExecutor(
            tool_manager=self.tool_manager,
            memory_manager=self.memory_manager,
            agent_name=self.name,
            agent_id=self._tool_assignment_agent_id or self._db_agent_id,
            sub_agent_parent_id=self._db_agent_id,
            allowed_tool_names={"capture_child_agent_context"},
        )
        tool_calls = [
            {
                "id": "tc_capture_context_tool",
                "type": "function",
                "function": {
                    "name": "capture_child_agent_context",
                    "arguments": "{}",
                },
            }
        ]
        async for event in executor.execute(
            tool_calls=tool_calls,
            context=context,
            content="",
            request_context=kwargs.get("request_context"),
        ):
            yield event
        yield Event.delta(
            call_id=context.call_id,
            content="done",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class _TypedHandoffInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: int


class _NullableHandoffInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: int
    note: str | None = None


class _VoiceStyleHandoffInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: int
    voice: str
    style: str
    verbosity: str


class _ControlCollisionHandoffInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: int
    model: str
    temperature: float
    reasoning: str
    reasoning_effort: str
    blocking: bool
    verbosity: str


class _TypedHandoffSubAgent(SubAgent):
    _sub_agent_definition = dataclasses.replace(SubAgent._sub_agent_definition, input_model=_TypedHandoffInput)

    def __init__(self, name: str = "TypedHandoff"):
        super().__init__(name=name, description="Requires typed handoff input")
        self.called = False

    async def execute_as_tool(self, **kwargs):  # type: ignore[override]
        self.called = True
        yield Event.end(
            call_id=str(kwargs["call_id"]),
            result="should not run",
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
        )


class _CaptureInputSubAgent(SubAgent):
    _sub_agent_definition = dataclasses.replace(SubAgent._sub_agent_definition, input_model=_NullableHandoffInput)

    def __init__(self, name: str = "CaptureInput"):
        super().__init__(name=name, description="Captures validated handoff input")
        self.input_text: str | None = None
        self.run_kwargs: dict[str, object] = {}

    async def run(self, input: str, **kwargs):  # type: ignore[override]
        self.input_text = input
        self.run_kwargs = kwargs
        yield Event.end(
            call_id=str(kwargs["call_id"]),
            result=input,
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
        )


class _VoiceStyleCaptureInputSubAgent(_CaptureInputSubAgent):
    _sub_agent_definition = dataclasses.replace(SubAgent._sub_agent_definition, input_model=_VoiceStyleHandoffInput)


class _ControlCollisionCaptureInputSubAgent(_CaptureInputSubAgent):
    _sub_agent_definition = dataclasses.replace(
        SubAgent._sub_agent_definition, input_model=_ControlCollisionHandoffInput
    )


@pytest.mark.asyncio
async def test_dispatch_routes_sub_agent_by_role_not_name():
    """End-to-end: a tool_call against a sub-agent reaches the SubAgent's ``_do``.

    This is the positive regression for the whole refactor: if the
    discriminator or lookup path changes and sub-agents stop being
    dispatched, this test notices via the missing END event.
    """
    master = Agent(name="DispatchMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    master.register_sub_agent(_EchoSubAgent(name="DispatchSub"))

    tool_calls = [
        {
            "id": "tc_dispatch_1",
            "type": "function",
            "function": {
                "name": "DispatchSub",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )

    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = []
    async for ev in executor.execute(tool_calls=tool_calls, context=context, content=""):
        events.append(ev)

    # The sub-agent's END event must appear on the tool_call id.
    ends = [e for e in events if e.type == EventType.END and e.call_id == "tc_dispatch_1"]
    assert ends, "Sub-agent dispatch must surface an END event under the tool_call id"


@pytest.mark.asyncio
async def test_blocking_sub_agent_dispatch_is_approval_gated():
    get_approval_manager.cache_clear()
    async with tenant_context("tenant-a"):
        try:
            master = Agent(name="ApprovalMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
            sub = _CaptureRunKwargsSubAgent(name="ApprovalSub")
            sub.approval_config = ApprovalConfig(timeout_seconds=30)
            master.register_sub_agent(sub)

            tool_calls = [
                {
                    "id": "tc_approval_sub",
                    "type": "function",
                    "function": {
                        "name": "ApprovalSub",
                        "arguments": json.dumps({"message": "go"}),
                    },
                }
            ]
            context = ExecutionContext(
                call_id=build_call_id("approval_parent"),
                stream=True,
                verbose=True,
                conversation_history=[],
                user_id=canonical_test_user_id("auth0|approval-user"),
            )
            executor = ToolExecutor(
                tool_manager=master.tool_manager,
                memory_manager=master.memory_manager,
                agent_name=master.name,
            )

            events: list[Event] = []
            async for event in executor.execute(
                tool_calls=tool_calls,
                context=context,
                content="",
                request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
            ):
                events.append(event)
                if event.type is EventType.APPROVAL_REQUIRED:
                    assert sub.run_kwargs == {}
                    assert event.call_id == "tc_approval_sub"
                    assert event.parent_call_id == context.call_id
                    await get_approval_manager().respond_to_approval(
                        event.content["id"],
                        ApprovalStatus.APPROVED,
                        canonical_test_user_id("auth0|approval-user"),
                    )

            assert any(event.type == EventType.APPROVAL_APPROVED for event in events)
            assert any(event.type == EventType.END and event.call_id == "tc_approval_sub" for event in events)
            assert sub.run_kwargs["parent_call_id"] == context.call_id
        finally:
            get_approval_manager.cache_clear()


@pytest.mark.asyncio
async def test_dispatch_binds_child_agent_context_before_sub_agent_do_wrapper(monkeypatch):
    clear_context()
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-a"), agent_id="parent-agent-id"
    )
    _ContextCapturingToolSubAgent.seen_do_agent_id = None
    _ContextCapturingToolSubAgent.seen_tool_agent_id = None

    master = Agent(name="ContextDispatchMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    master.config.id = "parent-agent-id"
    master._db_agent_id = "parent-agent-id"
    sub = _ContextCapturingToolSubAgent(name="ContextDispatchSub")
    sub._tool_assignment_agent_id = "parent-agent-id"
    authority = AsyncMock()
    monkeypatch.setattr("framework.agents.tool_executor.require_active_agent_tools", authority)
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "tc_context_dispatch_1",
            "type": "function",
            "function": {
                "name": "ContextDispatchSub",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
        agent_id=master._db_agent_id,
    )

    try:
        events = [
            event
            async for event in executor.execute(
                tool_calls=tool_calls,
                context=context,
                content="",
                request_context=RuntimeContext(memory_enabled=True),
            )
        ]
    finally:
        clear_context()

    assert any(event.type == EventType.END and event.call_id == "tc_context_dispatch_1" for event in events)
    assert _ContextCapturingToolSubAgent.seen_do_agent_id == "child-agent-id"
    assert _ContextCapturingToolSubAgent.seen_tool_agent_id == "child-agent-id"
    assert {call.args[1] for call in authority.await_args_list} == {"parent-agent-id"}


@pytest.mark.asyncio
async def test_dispatch_skips_known_empty_scoped_history_and_emits_quiet_progress(monkeypatch):
    master = Agent(name="FastPathDispatchMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    sub = _CaptureRunKwargsSubAgent(name="FastPathDispatchSub")
    master.register_sub_agent(sub)

    get_scoped_history = AsyncMock(return_value=([{"role": "user", "content": "old"}], [1]))
    start_part = AsyncMock(return_value=object())
    record_query = AsyncMock(return_value=SimpleNamespace(id="delegated_part"))
    monkeypatch.setattr("framework.agents.tool_executor.get_sub_agent_scoped_history_cached", get_scoped_history)
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.start_execution_part",
        start_part,
    )
    monkeypatch.setattr(
        "framework.agents.tool_executor.ExecutionService.record_delegated_query",
        record_query,
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox"))

    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox_1"))

    tool_calls = [
        {
            "id": "tc_fast_path_1",
            "type": "function",
            "function": {
                "name": "FastPathDispatchSub",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=False,
        conversation_id="conv-fast-path",
        conversation_history=[{"role": MessageRole.USER, "content": "go"}],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="")]

    get_scoped_history.assert_not_awaited()
    assert sub.run_kwargs["conversation_history"] == []
    assert "conversation_history_seq_map" not in sub.run_kwargs
    assert sub.run_kwargs["skip_initial_pending_injection_check"] is True
    assert context.get_custom_metrics()["sub_agent_scoped_history_empty_fast_path"] is True
    progress_events = [
        event
        for event in events
        if event.type == EventType.DELTA
        and isinstance(event.content, dict)
        and event.content.get("type") == "tool_progress"
    ]
    assert [event.content["phase"] for event in progress_events] == ["running", "completed"]
    assert all(event.call_id == "tc_fast_path_1" for event in progress_events)
    assert all(event.metadata.additional_data["live_output"] is True for event in progress_events)
    assert not any(event.type == EventType.END and event.call_id == "tc_fast_path_1" for event in events)


@pytest.mark.asyncio
async def test_dispatch_applies_sub_agent_tool_response_preferences():
    master = Agent(name="ReasoningOverrideMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    sub = _CaptureRunKwargsSubAgent(name="ReasoningOverrideSub")
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "tc_reasoning_override_1",
            "type": "function",
            "function": {
                "name": "ReasoningOverrideSub",
                "arguments": json.dumps(
                    {
                        "message": "go",
                        "voice": "friendly",
                        "style": "balanced",
                        "verbosity": "low",
                    }
                ),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = [
        event
        async for event in executor.execute(
            tool_calls=tool_calls,
            context=context,
            content="",
            params=LLMCallOverrides(reasoning=ReasoningConfig(mode="effort", effort="low"), show_reasoning=False),
        )
    ]

    assert any(event.type == EventType.END and event.call_id == "tc_reasoning_override_1" for event in events)
    assert sub.run_kwargs["reasoning"] is None
    assert sub.run_kwargs["include_reasoning"] is None
    assert "reasoning_effort" not in sub.run_kwargs
    assert sub.run_kwargs["show_reasoning"] is False
    assert sub.run_kwargs["verbosity"] == "low"
    request_context = sub.run_kwargs.get("request_context")
    assert isinstance(request_context, RuntimeContext)
    assert request_context.agent_response_preferences == {
        "voice": "friendly",
        "style": "balanced",
        "verbosity": "low",
    }


@pytest.mark.asyncio
async def test_dispatch_does_not_inherit_parent_reasoning_by_default():
    master = Agent(name="ParentReasoningMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    sub = _CaptureRunKwargsSubAgent(name="DefaultReasoningSub")
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "tc_default_reasoning_1",
            "type": "function",
            "function": {
                "name": "DefaultReasoningSub",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = [
        event
        async for event in executor.execute(
            tool_calls=tool_calls,
            context=context,
            content="",
            params=LLMCallOverrides(reasoning=ReasoningConfig(mode="effort", effort="low")),
        )
    ]

    assert any(event.type == EventType.END and event.call_id == "tc_default_reasoning_1" for event in events)
    assert sub.run_kwargs["reasoning"] is None
    assert "reasoning_effort" not in sub.run_kwargs


@pytest.mark.asyncio
async def test_dispatch_propagates_explicit_generation_overrides():
    master = Agent(name="ParentGenerationMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    sub = _CaptureRunKwargsSubAgent(name="ConfiguredGenerationSub")
    master.register_sub_agent(sub)
    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    async for _event in executor.execute(
        tool_calls=[
            {
                "id": "tc_generation_override_1",
                "type": "function",
                "function": {
                    "name": "ConfiguredGenerationSub",
                    "arguments": json.dumps({"message": "go"}),
                },
            }
        ],
        context=context,
        content="",
        params=LLMCallOverrides(
            max_tokens=2400,
            top_p=0.8,
            frequency_penalty=0.2,
            presence_penalty=-0.1,
        ),
    ):
        pass

    assert sub.run_kwargs["max_tokens"] == 2400
    assert sub.run_kwargs["top_p"] == 0.8
    assert sub.run_kwargs["frequency_penalty"] == 0.2
    assert sub.run_kwargs["presence_penalty"] == -0.1


@pytest.mark.asyncio
async def test_dispatch_excludes_reasoning_from_sub_agent_tool_result():
    """The actual parent tool-call path must not feed sub-agent reasoning back as tool output."""
    master = Agent(name="ReasoningDispatchMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    master.register_sub_agent(_ReasoningEchoSubAgent(name="ReasoningDispatchSub"))

    tool_calls = [
        {
            "id": "tc_reasoning_1",
            "type": "function",
            "function": {
                "name": "ReasoningDispatchSub",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]

    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )

    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = []
    async for ev in executor.execute(tool_calls=tool_calls, context=context, content=""):
        events.append(ev)

    reasoning_deltas = [
        e
        for e in events
        if e.type == EventType.DELTA
        and e.call_id == "tc_reasoning_1"
        and getattr(e.metadata, "content_type", None) == "reasoning"
    ]
    assert [e.content for e in reasoning_deltas] == ["private reasoning"]

    end = next(e for e in events if e.type == EventType.END and e.call_id == "tc_reasoning_1")
    assert end.content["result"] == "ack"
    assert "reasoning_summary" not in end.content

    tool_messages = [m for m in context.conversation_history if m.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "tc_reasoning_1"
    assert json.loads(tool_messages[0]["content"]) == "ack"


@pytest.mark.asyncio
async def test_dispatch_forwards_nested_reasoning_when_verbose_false():
    """Nested sub-agent reasoning is live timeline data, but not tool result text."""
    master = Agent(name="NonVerboseReasoningDispatchMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    master.register_sub_agent(_ReasoningEchoSubAgent(name="NonVerboseReasoningDispatchSub"))

    tool_calls = [
        {
            "id": "tc_non_verbose_reasoning_1",
            "type": "function",
            "function": {
                "name": "NonVerboseReasoningDispatchSub",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]

    root_call_id = build_call_id("dispatch_parent")
    context = ExecutionContext(
        call_id=root_call_id,
        root_call_id=root_call_id,
        stream=True,
        verbose=False,
        conversation_history=[],
    )

    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="")]

    reasoning_deltas = [
        event
        for event in events
        if event.type == EventType.DELTA
        and event.call_id == "tc_non_verbose_reasoning_1"
        and getattr(event.metadata, "content_type", None) == "reasoning"
    ]
    assert [event.content for event in reasoning_deltas] == ["private reasoning"]
    assert all(event.parent_call_id == root_call_id for event in reasoning_deltas)

    visible_text_deltas = [
        event
        for event in events
        if event.type == EventType.DELTA
        and event.call_id == "tc_non_verbose_reasoning_1"
        and getattr(event.metadata, "content_type", None) != "reasoning"
        and event.content == "ack"
    ]
    assert visible_text_deltas == []

    tool_messages = [message for message in context.conversation_history if message.get("role") == MessageRole.TOOL]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "tc_non_verbose_reasoning_1"
    assert json.loads(tool_messages[0]["content"]) == "ack"


@pytest.mark.asyncio
async def test_dispatch_validates_sub_agent_schema_before_calling_sub_agent():
    master = Agent(name="TypedHandoffMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    sub = _TypedHandoffSubAgent(name="TypedHandoffSub")
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "tc_typed_1",
            "type": "function",
            "function": {
                "name": "TypedHandoffSub",
                "arguments": json.dumps({"account_id": "not-an-int"}),
            },
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="")]

    assert sub.called is False
    error = next(event for event in events if event.type == EventType.ERROR and event.call_id == "tc_typed_1")
    assert "Invalid sub-agent input" in error.content["error_message"]


async def _execute_model_override_capture(
    *,
    model: str | None = None,
    request_context: RuntimeContext | None = None,
) -> tuple[list[Event], _CaptureRunKwargsSubAgent]:
    master = Agent(name="ModelOverrideDispatchMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    sub = _CaptureRunKwargsSubAgent(name="ModelOverrideDispatchSub")
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "tc_model_override_1",
            "type": "function",
            "function": {
                "name": "ModelOverrideDispatchSub",
                "arguments": json.dumps({"message": "go"}),
            },
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = [
        event
        async for event in executor.execute(
            tool_calls=tool_calls,
            context=context,
            content="",
            params=LLMCallOverrides(model=model),
            request_context=request_context,
        )
    ]
    return events, sub


@pytest.mark.asyncio
async def test_a_delegation_without_a_model_runs_the_sub_agent_on_its_own_model_not_the_parent_run_model():
    """Fails when the parent run's model (the composer choice) reaches a sub-agent whose call names no model."""
    events, sub = await _execute_model_override_capture(model="openai/gpt-5.4")

    assert any(event.type == EventType.END and event.call_id == "tc_model_override_1" for event in events)
    assert sub.run_kwargs["model"] is None
    assert sub.run_kwargs["reasoning"] is None


@pytest.mark.asyncio
async def test_dispatch_rejects_invalid_parent_model_override():
    with pytest.raises(ValueError, match="Unsupported model override 'null'"):
        await _execute_model_override_capture(model="null")


@pytest.mark.asyncio
async def test_dispatch_preserves_explicit_null_typed_sub_agent_fields_without_control_noise():
    master = Agent(name="NullableHandoffMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    sub = _CaptureInputSubAgent(name="NullableHandoffSub")
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "tc_nullable_1",
            "type": "function",
            "function": {
                "name": "NullableHandoffSub",
                "arguments": json.dumps({"account_id": 123, "note": None}),
            },
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="")]

    assert any(event.type == EventType.END and event.call_id == "tc_nullable_1" for event in events)
    assert sub.input_text is not None
    # Single extraction (in ``execute_as_tool``) wraps the payload-only handoff
    # as a structured prompt; control fields never reach it.
    prefix = "Structured input:\n"
    assert sub.input_text.startswith(prefix)
    delegated_payload = json.loads(sub.input_text[len(prefix) :])
    assert delegated_payload["note"] is None
    assert "model" not in delegated_payload
    assert "temperature" not in delegated_payload
    assert "reasoning_effort" not in delegated_payload


def test_voice_style_handoff_fields_remain_payload_when_custom_model_owns_them():
    sub = _VoiceStyleCaptureInputSubAgent(name="VoiceStyleHandoffSub")

    payload = {
        "account_id": 123,
        "voice": "customer",
        "style": "informal",
        "verbosity": "business-detail",
        "blocking": True,
    }

    delegated_input = sub._extract_message_from_tool_input(json.dumps(payload))

    assert delegated_input == (
        'Structured input:\n{"account_id": 123, "style": "informal", '
        '"verbosity": "business-detail", "voice": "customer"}'
    )


@pytest.mark.asyncio
async def test_direct_execute_as_tool_preserves_custom_voice_style_payload_fields():
    sub = _VoiceStyleCaptureInputSubAgent(name="VoiceStyleDirectSub")

    events = [
        event
        async for event in sub.execute_as_tool(
            message=None,
            account_id=123,
            voice="customer",
            style="informal",
            verbosity="business-detail",
        )
    ]

    assert events
    # Extraction now happens once in ``execute_as_tool``; ``run`` receives the
    # extracted prompt. The custom model owns voice/style/verbosity, so they
    # stay as structured payload rather than runtime controls.
    assert isinstance(sub.input_text, str)
    prefix = "Structured input:\n"
    assert sub.input_text.startswith(prefix)
    assert json.loads(sub.input_text[len(prefix) :]) == {
        "account_id": 123,
        "voice": "customer",
        "style": "informal",
        "verbosity": "business-detail",
    }
    assert sub.run_kwargs["verbosity"] is None


@pytest.mark.asyncio
async def test_direct_execute_as_tool_preserves_custom_control_collision_payload_fields():
    sub = _ControlCollisionCaptureInputSubAgent(name="ControlCollisionDirectSub")

    events = [
        event
        async for event in sub.execute_as_tool(
            message=None,
            account_id=123,
            model="business-model",
            temperature=0.7,
            reasoning="business-reasoning",
            reasoning_effort="business-effort",
            blocking=True,
            verbosity="business-detail",
        )
    ]

    assert events
    # The custom model owns every control-named field, so all are structured
    # payload; ``run`` receives the single-extracted prompt.
    assert isinstance(sub.input_text, str)
    prefix = "Structured input:\n"
    assert sub.input_text.startswith(prefix)
    assert json.loads(sub.input_text[len(prefix) :]) == {
        "account_id": 123,
        "model": "business-model",
        "temperature": 0.7,
        "reasoning": "business-reasoning",
        "reasoning_effort": "business-effort",
        "blocking": True,
        "verbosity": "business-detail",
    }
    assert sub.run_kwargs["model"] is None
    assert sub.run_kwargs["temperature"] is None
    assert "reasoning_effort" not in sub.run_kwargs
    assert sub.run_kwargs["blocking"] is True
    assert sub.run_kwargs["verbosity"] is None


class _DoInputCaptureSubAgent(SubAgent):
    """Default-schema sub-agent that records the message ``_do`` actually receives."""

    def __init__(self, name: str = "DoInputCapture"):
        super().__init__(name=name, description="Captures the extracted delegated message")
        self.do_input: object | None = None

    async def _do(self, input, context: ExecutionContext, **_kwargs):  # type: ignore[override]
        self.do_input = input
        yield Event.end(
            call_id=context.call_id,
            result="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
        )


@pytest.mark.asyncio
async def test_json_valued_delegated_message_survives_single_extraction():
    """A delegated ``message`` that is itself valid JSON must reach ``_do`` verbatim.

    Extraction happens exactly once in ``execute_as_tool``; ``_do`` no longer
    re-extracts, so a JSON-string message can never be mangled into
    "Structured input:" form by a second extraction pass.
    """
    master = Agent(name="JsonMessageMaster", llm_config={"model": "openai/gpt-5.4"})
    sub = _DoInputCaptureSubAgent(name="JsonMessageSub")
    master.register_sub_agent(sub)

    json_message = '{"nested": "value", "count": 2}'
    tool_calls = [
        {
            "id": "tc_json_message",
            "type": "function",
            "function": {
                "name": "JsonMessageSub",
                "arguments": json.dumps({"message": json_message, "blocking": True}),
            },
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("json_message_parent"),
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    async for _ in executor.execute(tool_calls=tool_calls, context=context, content=""):
        pass

    # The exact JSON string, not a re-serialized "Structured input:" wrapper.
    assert sub.do_input == json_message


@contextlib.asynccontextmanager
async def _noop_execution_guard(**_kwargs):
    yield


@pytest.fixture(autouse=True)
def _active_tool_assignment_authority(monkeypatch):
    # The recheck opens one shared session before calling the (here stubbed)
    # require_* functions, so the fake DB must satisfy session acquisition.
    monkeypatch.setattr("framework.agents.tool_executor.get_database", AsyncMock(return_value=_RecheckDb()))
    monkeypatch.setattr("framework.agents.tool_executor.execution_guard", _noop_execution_guard)
    monkeypatch.setattr("framework.agents.tool_executor.execution_start_guard", _noop_execution_guard)
    monkeypatch.setattr("framework.agents.tool_executor.require_active_agent_tools", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "framework.agents.tool_executor.require_active_sub_agent_relationships",
        AsyncMock(return_value=None),
    )


# ===========================================================================
# Dispatch recheck exercised with the REAL authority functions (only the DB
# row fetch under them is patched). These override the module autouse stub so
# the enforcement seam actually runs.
# ===========================================================================


class _RecheckSession:
    async def __aenter__(self) -> _RecheckSession:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _RecheckDb:
    def async_session_factory(self) -> _RecheckSession:
        return _RecheckSession()


def _use_real_authority(monkeypatch, *, tool_snapshot=None, relationship_snapshot=None):
    """Restore the real require_* seam and patch only the DB row fetch beneath it."""
    monkeypatch.setattr("framework.agents.tool_executor.get_database", AsyncMock(return_value=_RecheckDb()))
    monkeypatch.setattr("framework.agents.tool_executor.require_active_agent_tools", require_active_agent_tools)
    monkeypatch.setattr(
        "framework.agents.tool_executor.require_active_sub_agent_relationships",
        require_active_sub_agent_relationships,
    )
    if tool_snapshot is not None:
        monkeypatch.setattr(
            "framework.services.agent_tool_assignment_service.get_active_agent_tool_assignments",
            tool_snapshot,
        )
    if relationship_snapshot is not None:
        monkeypatch.setattr(
            "framework.services.agent_relationship_authority_service.get_active_sub_agent_relationships",
            relationship_snapshot,
        )


@pytest.mark.asyncio
async def test_dispatch_recheck_allows_active_sub_agent(monkeypatch):
    master = Agent(name="RecheckActiveMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    master._db_agent_id = "parent-id"
    sub = _EchoSubAgent(name="RecheckActiveSub")
    sub._db_agent_id = "child-id"
    master.register_sub_agent(sub)

    async def relationships(_db, parent_ids, *, session=None):
        return {
            parent_id: (
                (ActiveSubAgentRelationship(child_id="child-id", child_name="RecheckActiveSub", fingerprint="fp"),)
                if parent_id == "parent-id"
                else ()
            )
            for parent_id in parent_ids
        }

    _use_real_authority(monkeypatch, relationship_snapshot=relationships)

    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
        agent_id="parent-id",
    )
    tool_calls = [
        {
            "id": "tc_recheck_active",
            "type": "function",
            "function": {"name": "RecheckActiveSub", "arguments": json.dumps({"message": "go"})},
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("recheck_active_parent"), stream=True, verbose=True, conversation_history=[]
    )

    events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="")]
    assert any(event.type == EventType.END and event.call_id == "tc_recheck_active" for event in events)


@pytest.mark.asyncio
async def test_dispatch_recheck_blocks_disabled_tool(monkeypatch):
    master = Agent(name="RecheckDisabledToolMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    master._db_agent_id = "parent-id"
    master.register_tool(Tool(name="live_tool", description="t", func=lambda: "ok"))

    async def empty_tool_snapshot(_db, agent_ids, *, session=None, mcp_runtime=None):
        # Tool no longer active: its assignment vanished mid-turn.
        return {}

    _use_real_authority(monkeypatch, tool_snapshot=empty_tool_snapshot)

    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
        agent_id="parent-id",
    )
    tool_calls = [
        {
            "id": "tc_recheck_disabled_tool",
            "type": "function",
            "function": {"name": "live_tool", "arguments": "{}"},
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("recheck_disabled_parent"), stream=True, verbose=True, conversation_history=[]
    )

    with pytest.raises(AgentToolAuthorityError):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content=""):
            pass


@pytest.mark.asyncio
async def test_delegating_to_a_revoked_child_returns_a_tool_error_and_the_turn_completes(monkeypatch):
    """Eval run eval_3a3311b3efe547f2a7c876cb: 10 candidate chats died with InactiveSubAgentRelationshipError.

    The agent graph changed mid-run, the agent then called a child it could no longer delegate to, and the
    whole run ended as ``internal_error``. The call must instead come back to the model as a failed tool
    result it can act on, while an allowed child in the same batch still runs.
    """
    delegator = Agent(
        name="DefaultSubAgent",
        description="t",
        llm_service=MockLLMService(
            responses=[None, "Answered without ResearchAgent."],
            tool_calls_responses=[
                [
                    SimpleNamespace(
                        id="tc_revoked",
                        function=SimpleNamespace(name="ResearchAgent", arguments=json.dumps({"message": "dig"})),
                    ),
                    SimpleNamespace(
                        id="tc_allowed",
                        function=SimpleNamespace(name="SlackAgent", arguments=json.dumps({"message": "look"})),
                    ),
                ],
                [],
            ],
        ),
        max_turns=2,
        llm_config={"model": "openai/gpt-5.4"},
    )
    delegator._db_agent_id = "default-sub-agent-id"
    for name, child_id in (("ResearchAgent", "research-id"), ("SlackAgent", "slack-id")):
        child = _EchoSubAgent(name=name)
        child._db_agent_id = child_id
        delegator.register_sub_agent(child)

    async def only_slack_remains(_db, parent_ids, *, session=None):
        return {
            parent_id: (ActiveSubAgentRelationship(child_id="slack-id", child_name="SlackAgent", fingerprint="fp"),)
            for parent_id in parent_ids
        }

    _use_real_authority(monkeypatch, relationship_snapshot=only_slack_remains)
    monkeypatch.setattr("framework.agents.agent.get_database", AsyncMock(return_value=_RecheckDb()))
    # The in-memory delegator carries a DB id but no catalog: it has no artifact assignments,
    # and its tool rows are completed through the outbox, which has no database here.
    monkeypatch.setattr(
        "framework.services.runtime_resource_catalog.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr("framework.agents.tool_executor.enqueue_outbox", AsyncMock(return_value="outbox"))

    async def no_guardrails(**_kwargs):
        return GuardrailExecutionPlan()

    monkeypatch.setattr(delegator, "_resolve_and_enforce_prompt_guardrails", no_guardrails)

    events = [
        event
        async for event in delegator.run(
            input="who owns the renewal?",
            conversation_history=[],
            request_context=RuntimeContext(
                memory_enabled=True,
                agent_invocation_mode=AgentInvocationMode.DIRECT,
                context_snapshots={delegator.name: {}},
            ),
        )
    ]

    assert (events[-1].type, events[-1].parent_call_id, events[-1].content["error_type"]) == (EventType.END, None, None)
    second_request = delegator._llm_service.calls_made[1]["messages"]
    tool_results = {
        message["tool_call_id"]: json.loads(message["content"])
        for message in second_request
        if message["role"] == "tool"
    }
    assert tool_results["tc_allowed"] == "ack"
    revoked = tool_results["tc_revoked"]
    assert (revoked["error_type"], revoked["retryable"]) == ("ToolNotFoundError", False)
    assert classify_agent_chat_error(error_type=revoked["error_type"])["error_category"] == "tool_unavailable"


@pytest.mark.asyncio
async def test_sub_agent_disabled_during_approval_wait_blocks_execution(monkeypatch):
    """A sub-agent detached mid-approval-wait must not dispatch after approval:
    the post-approval recheck raises a loud authority error and the child never runs."""
    get_approval_manager.cache_clear()
    async with tenant_context("tenant-a"):
        try:
            master = Agent(name="ApprovalRaceMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
            master._db_agent_id = "parent-id"
            sub = _CaptureRunKwargsSubAgent(name="ApprovalRaceSub")
            sub._db_agent_id = "child-id"
            sub.approval_config = ApprovalConfig(timeout_seconds=30)
            master.register_sub_agent(sub)

            reads = {"n": 0}

            async def relationships(_db, parent_ids, *, session=None):
                reads["n"] += 1
                # The pre-dispatch recheck sees the active edge; the post-approval
                # recheck (second read) sees it removed.
                active = reads["n"] == 1
                return {
                    parent_id: (
                        (
                            ActiveSubAgentRelationship(
                                child_id="child-id", child_name="ApprovalRaceSub", fingerprint="fp"
                            ),
                        )
                        if active and parent_id == "parent-id"
                        else ()
                    )
                    for parent_id in parent_ids
                }

            _use_real_authority(monkeypatch, relationship_snapshot=relationships)

            executor = ToolExecutor(
                tool_manager=master.tool_manager,
                memory_manager=master.memory_manager,
                agent_name=master.name,
                agent_id="parent-id",
            )
            tool_calls = [
                {
                    "id": "tc_approval_race",
                    "type": "function",
                    "function": {"name": "ApprovalRaceSub", "arguments": json.dumps({"message": "go"})},
                }
            ]
            context = ExecutionContext(
                call_id=build_call_id("approval_race_parent"),
                stream=True,
                verbose=True,
                conversation_history=[],
                user_id=canonical_test_user_id("auth0|approval-user"),
            )

            events: list[Event] = []
            async for event in executor.execute(
                tool_calls=tool_calls,
                context=context,
                content="",
                request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
            ):
                events.append(event)
                if event.type is EventType.APPROVAL_REQUIRED:
                    assert sub.run_kwargs == {}
                    await get_approval_manager().respond_to_approval(
                        event.content["id"],
                        ApprovalStatus.APPROVED,
                        canonical_test_user_id("auth0|approval-user"),
                    )

            # The child never ran, and no APPROVAL_APPROVED was emitted (the recheck
            # fired before the approval event and aborted dispatch).
            assert sub.run_kwargs == {}
            assert not any(event.type == EventType.APPROVAL_APPROVED for event in events)
            assert reads["n"] >= 2, "the post-approval recheck must issue a second authority read"
            assert not any(event.type == EventType.END and event.call_id == "tc_approval_race" for event in events)
        finally:
            get_approval_manager.cache_clear()


@pytest.mark.asyncio
async def test_delegation_call_replays_with_the_arguments_it_was_sent_with():
    """The next turn's rebuild of a delegation call must render the live bytes.

    The executor appends the assistant's delegation call to the live history and
    persists the call's schema-validated arguments (defaults included) as the
    ``tool_request`` row. The following turn replays that row through the
    rebuilder. If the two renderings differ, every turn after a delegation
    re-writes the delegation turn into the provider prompt cache instead of
    reading it back.
    """
    master = Agent(name="ReplayDispatchMaster", description="t", llm_config={"model": "openai/gpt-5.4"})
    master.register_sub_agent(_EchoSubAgent(name="ReplayDispatchSub"))
    tool_calls = [
        {
            "id": "tc_replay_1",
            "type": "function",
            "function": {"name": "ReplayDispatchSub", "arguments": '{"message":"Find the café invoices"}'},
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("dispatch_parent"),
        conversation_id="conv_replay_dispatch",
        stream=True,
        verbose=True,
        conversation_history=[],
    )
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )

    with (
        patch(
            "framework.services.execution_service.ExecutionService.start_execution_part", new=AsyncMock()
        ) as start_part,
        patch("framework.services.execution_service.ExecutionService.record_delegated_query", new=AsyncMock()),
        patch("framework.agents.tool_executor.enqueue_outbox", new=AsyncMock(return_value="outbox_1")),
    ):
        _events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="")]

    persisted_arguments = next(
        call.kwargs["input_data"] for call in start_part.await_args_list if call.kwargs["call_id"] == "tc_replay_1"
    )
    # JSONB returns object keys shortest-first, not in insertion order.
    replayed_part = SimpleNamespace(
        id="tc_replay_1",
        call_id="tc_replay_1",
        tool_name="ReplayDispatchSub",
        input_data=dict(sorted(persisted_arguments.items(), key=lambda item: (len(item[0]), item[0]))),
        extra_metadata={},
    )
    replayed_call = tool_call_from_request_part(replayed_part, None)
    live_call = context.conversation_history[0]["tool_calls"][0]

    assert persisted_arguments["blocking"] is True
    assert live_call["function"]["arguments"] == replayed_call["function"]["arguments"]
