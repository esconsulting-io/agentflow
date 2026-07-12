"""
Regression pins for W2.1: SubAgent is a native tool-manager entry.

These tests guard the invariants that the refactor established. If a future
change re-introduces a parallel ``sub_agents`` registry, wraps a SubAgent in
a ``Tool``, or loses the ``role``-based discriminator, one of the assertions
below will fire.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel, ConfigDict
import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.context.tool_context import clear_context, get_agent_id
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.enums import ExecutionType, MessageRole
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.services.agent_relationship_authority_service import (
    ActiveSubAgentRelationship,
    InactiveSubAgentRelationshipError,
    require_active_sub_agent_relationships,
)
from framework.services.agent_tool_assignment_service import (
    AgentToolAuthorityError,
    require_active_agent_tools,
)
from framework.services.approval_manager import get_approval_manager
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.core, pytest.mark.sub_agents]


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
            agent_id=self._db_agent_id,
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
    reasoning_effort: str
    blocking: bool
    verbosity: str


class _TypedHandoffSubAgent(SubAgent):
    _sub_agent_input_model = _TypedHandoffInput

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
    _sub_agent_input_model = _NullableHandoffInput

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
    _sub_agent_input_model = _VoiceStyleHandoffInput


class _ControlCollisionCaptureInputSubAgent(_CaptureInputSubAgent):
    _sub_agent_input_model = _ControlCollisionHandoffInput


def test_register_sub_agent_stores_subagent_directly_in_tool_manager():
    """A registered sub-agent IS the tool_manager entry — not a Tool wrapper.

    If this fails, someone put back a fake-Tool wrapper around SubAgent.
    """
    master = Agent(name="M1", description="t")
    sub = _EchoSubAgent(name="DirectSub")
    master.register_sub_agent(sub)

    entry = master.tool_manager.get_tool("DirectSub")
    assert entry is sub, "tool_manager must store the SubAgent instance itself, not a wrapper"
    assert not isinstance(entry, Tool), "SubAgent entries must not be wrapped in Tool"
    assert isinstance(entry, SubAgent), "tool_manager entry must remain a SubAgent"


def test_tool_manager_entry_role_is_sub_agent():
    """Dispatch relies on ``entry.role == SUB_AGENT``.

    If this fails, the discriminator that ToolExecutor uses to branch
    sub-agent vs tool was dropped or renamed.
    """
    master = Agent(name="M2", description="t")
    master.register_sub_agent(_EchoSubAgent(name="RoleSub"))

    entry = master.tool_manager.get_tool("RoleSub")
    assert entry is not None
    assert entry.role == ExecutionType.SUB_AGENT


def test_agent_has_no_parallel_sub_agents_dict():
    """The ``_sub_agents`` parallel registry must stay gone.

    If a future patch re-introduces a separate name→SubAgent dict, this
    test fails before it can silently drift out of sync with the
    tool_manager-backed source of truth.
    """
    master = Agent(name="M3", description="t")
    master.register_sub_agent(_EchoSubAgent(name="NoParallelSub"))

    # The public property ``sub_agents`` is a computed view, not a stored dict
    # — remove it via the type to prove nothing else holds state.
    assert not hasattr(master, "_sub_agents"), (
        "Agent must not maintain a parallel ``_sub_agents`` dict; the tool_manager "
        "is the single source of truth for sub-agent registrations."
    )
    # ``sub_agents`` is a property view that projects over the tool_manager.
    view_attr = type(master).__dict__.get("sub_agents")
    assert isinstance(view_attr, property), "Agent.sub_agents must be a computed property view"


def test_tool_executor_constructor_does_not_accept_sub_agents_kwarg():
    """``ToolExecutor(sub_agents=...)`` must stay dropped.

    The constructor takes tool_manager + memory_manager; sub-agents are
    resolved from tool_manager by role. If this fails, someone added a
    shim that threads a ``sub_agents`` dict in parallel again.
    """
    sig = inspect.signature(ToolExecutor.__init__)
    assert "sub_agents" not in sig.parameters, (
        "ToolExecutor must not accept a ``sub_agents`` kwarg — sub-agents are looked up from ``tool_manager`` by role."
    )


def test_tool_executor_has_no_sub_agents_attribute():
    """The executor must not store a ``sub_agents`` attribute on instances."""
    master = Agent(name="M4", description="t")
    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
    )
    assert not hasattr(executor, "sub_agents"), (
        "ToolExecutor must not carry a ``sub_agents`` attribute; dispatch is "
        "driven by ``tool_manager.get_tool(name).role``."
    )


def test_tool_does_not_expose_callable_type_kwarg_or_sub_agent_instance():
    """The fake-Tool wrapper's marker fields must stay removed.

    If someone reintroduces ``callable_type=`` or ``sub_agent_instance=``
    kwargs on ``Tool``, this test fires before the old wrapper pattern
    can sneak back in.
    """
    t = Tool(name="plain_tool", description="t", func=lambda: None)
    assert not hasattr(t, "callable_type"), (
        "Tool.callable_type was used to mark fake-Tool sub-agent wrappers; "
        "it must stay removed now that SubAgent has its own registry entry."
    )
    assert not hasattr(t, "sub_agent_instance"), (
        "Tool.sub_agent_instance was the back-reference from the fake-Tool "
        "wrapper to the real SubAgent; it must stay removed."
    )
    assert t.role == ExecutionType.TOOL


def test_sub_agent_exposes_tool_protocol_surface():
    """SubAgent must expose the same surface ToolManager expects from Tool.

    If a rename drops one of these, ToolManager will silently fall back
    to empty dicts in ``_format_tools`` — easy to miss without this pin.
    """
    sub = _EchoSubAgent(name="SurfaceSub")
    # Identity / routing surface
    assert isinstance(sub.id, str) and sub.id
    assert sub.name == "SurfaceSub"
    assert sub.role == ExecutionType.SUB_AGENT
    # LLM-facing schema surface
    assert callable(sub.get_tool_definition)
    tool_def = sub.get_tool_definition()
    assert tool_def["type"] == "function"
    assert tool_def["function"]["name"] == "SurfaceSub"
    # ToolManager reads these directly for API/internal serialization
    assert isinstance(sub.input_schema_openai, dict)
    assert sub.args_schema is not None


@pytest.mark.asyncio
async def test_dispatch_routes_sub_agent_by_role_not_name():
    """End-to-end: a tool_call against a sub-agent reaches the SubAgent's ``_do``.

    This is the positive regression for the whole refactor: if the
    discriminator or lookup path changes and sub-agents stop being
    dispatched, this test notices via the missing END event.
    """
    master = Agent(name="DispatchMaster", description="t")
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
    try:
        master = Agent(name="ApprovalMaster", description="t")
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

        async def _drain() -> None:
            async for event in executor.execute(tool_calls=tool_calls, context=context, content=""):
                events.append(event)

        task = asyncio.create_task(_drain())
        try:
            for _ in range(100):
                required = [event for event in events if event.type == EventType.APPROVAL_REQUIRED]
                if required:
                    break
                await asyncio.sleep(0.01)
            assert required
            assert sub.run_kwargs == {}
            approval_event = required[0]
            assert approval_event.call_id == "tc_approval_sub"
            assert approval_event.parent_call_id == context.call_id
            approval_id = approval_event.content["id"]
            await get_approval_manager().respond_to_approval(
                approval_id,
                ApprovalStatus.APPROVED,
                canonical_test_user_id("auth0|approval-user"),
            )
            await task
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        assert any(event.type == EventType.APPROVAL_APPROVED for event in events)
        assert any(event.type == EventType.END and event.call_id == "tc_approval_sub" for event in events)
        assert sub.run_kwargs["parent_call_id"] == context.call_id
    finally:
        get_approval_manager.cache_clear()


@pytest.mark.asyncio
async def test_dispatch_binds_child_agent_context_before_sub_agent_do_wrapper():
    clear_context()
    set_full_context_fixture(
        bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-a"), agent_id="parent-agent-id"
    )
    _ContextCapturingToolSubAgent.seen_do_agent_id = None
    _ContextCapturingToolSubAgent.seen_tool_agent_id = None

    master = Agent(name="ContextDispatchMaster", description="t")
    master.config.id = "parent-agent-id"
    master._db_agent_id = "parent-agent-id"
    sub = _ContextCapturingToolSubAgent(name="ContextDispatchSub")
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
                request_context=RuntimeContext(),
            )
        ]
    finally:
        clear_context()

    assert any(event.type == EventType.END and event.call_id == "tc_context_dispatch_1" for event in events)
    assert _ContextCapturingToolSubAgent.seen_do_agent_id == "child-agent-id"
    assert _ContextCapturingToolSubAgent.seen_tool_agent_id == "child-agent-id"


@pytest.mark.asyncio
async def test_dispatch_skips_known_empty_scoped_history_and_emits_quiet_progress(monkeypatch):
    master = Agent(name="FastPathDispatchMaster", description="t")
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
async def test_dispatch_prefers_sub_agent_tool_reasoning_effort_over_defaults():
    master = Agent(name="ReasoningOverrideMaster", description="t")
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
                        "reasoning_effort": "high",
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
            params=LLMCallOverrides(reasoning_effort="low"),
            request_context=RuntimeContext(sub_agent_reasoning_effort="medium"),
        )
    ]

    assert any(event.type == EventType.END and event.call_id == "tc_reasoning_override_1" for event in events)
    assert sub.run_kwargs["reasoning_effort"] == "high"
    assert sub.run_kwargs["verbosity"] == "low"
    request_context = sub.run_kwargs.get("request_context")
    assert isinstance(request_context, RuntimeContext)
    assert request_context.agent_response_preferences == {
        "voice": "friendly",
        "style": "balanced",
        "verbosity": "low",
    }


@pytest.mark.asyncio
async def test_dispatch_does_not_inherit_parent_reasoning_effort_by_default():
    master = Agent(name="ParentReasoningMaster", description="t")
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
            params=LLMCallOverrides(reasoning_effort="low"),
        )
    ]

    assert any(event.type == EventType.END and event.call_id == "tc_default_reasoning_1" for event in events)
    assert sub.run_kwargs["reasoning_effort"] is None


@pytest.mark.asyncio
async def test_dispatch_uses_sub_agent_reasoning_effort_setting_when_present():
    master = Agent(name="SubAgentReasoningMaster", description="t")
    sub = _CaptureRunKwargsSubAgent(name="ConfiguredReasoningSub")
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "tc_configured_reasoning_1",
            "type": "function",
            "function": {
                "name": "ConfiguredReasoningSub",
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
            params=LLMCallOverrides(reasoning_effort="low"),
            request_context=RuntimeContext(sub_agent_reasoning_effort="medium"),
        )
    ]

    assert any(event.type == EventType.END and event.call_id == "tc_configured_reasoning_1" for event in events)
    assert sub.run_kwargs["reasoning_effort"] == "medium"


@pytest.mark.asyncio
async def test_dispatch_excludes_reasoning_from_sub_agent_tool_result():
    """The actual parent tool-call path must not feed sub-agent reasoning back as tool output."""
    master = Agent(name="ReasoningDispatchMaster", description="t")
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
    master = Agent(name="NonVerboseReasoningDispatchMaster", description="t")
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
    master = Agent(name="TypedHandoffMaster", description="t")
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
    tool_args: dict[str, object] | None = None,
    model: str | None = None,
    request_context: RuntimeContext | None = None,
) -> tuple[list[Event], _CaptureRunKwargsSubAgent]:
    master = Agent(name="ModelOverrideDispatchMaster", description="t")
    sub = _CaptureRunKwargsSubAgent(name="ModelOverrideDispatchSub")
    master.register_sub_agent(sub)

    tool_calls = [
        {
            "id": "tc_model_override_1",
            "type": "function",
            "function": {
                "name": "ModelOverrideDispatchSub",
                "arguments": json.dumps({"message": "go", **(tool_args or {})}),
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
@pytest.mark.parametrize("llm_supplied_model", ["gpt-4.1", "openai/gpt-5.5"])
async def test_dispatch_ignores_llm_supplied_sub_agent_model_override(llm_supplied_model: str):
    events, sub = await _execute_model_override_capture(
        tool_args={"model": llm_supplied_model},
        model="openai/gpt-5.4",
    )

    assert any(event.type == EventType.END and event.call_id == "tc_model_override_1" for event in events)
    assert sub.run_kwargs["model"] == "openai/gpt-5.4"


@pytest.mark.asyncio
async def test_dispatch_rejects_invalid_request_context_sub_agent_model_override():
    events, sub = await _execute_model_override_capture(request_context=RuntimeContext(sub_agent_model="null"))

    error = next(event for event in events if event.type == EventType.ERROR)
    assert "Invalid sub-agent model override" in error.content["error_message"]
    assert "'null'" in error.content["error_message"]
    assert sub.run_kwargs == {}


@pytest.mark.asyncio
async def test_dispatch_rejects_invalid_parent_model_override():
    with pytest.raises(ValueError, match="Unsupported model override 'null'"):
        await _execute_model_override_capture(model="null")


@pytest.mark.asyncio
async def test_dispatch_preserves_explicit_null_typed_sub_agent_fields_without_control_noise():
    master = Agent(name="NullableHandoffMaster", description="t")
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
        "reasoning_effort": "business-effort",
        "blocking": True,
        "verbosity": "business-detail",
    }
    assert sub.run_kwargs["model"] is None
    assert sub.run_kwargs["temperature"] is None
    assert sub.run_kwargs["reasoning_effort"] is None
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
    master = Agent(name="JsonMessageMaster")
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
    master = Agent(name="RecheckActiveMaster", description="t")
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
    master = Agent(name="RecheckDisabledToolMaster", description="t")
    master._db_agent_id = "parent-id"
    master.register_tool(Tool(name="live_tool", description="t", func=lambda: "ok"))

    async def empty_tool_snapshot(_db, agent_ids, *, session=None):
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
async def test_dispatch_recheck_blocks_deactivated_relationship(monkeypatch):
    master = Agent(name="RecheckDeactivatedMaster", description="t")
    master._db_agent_id = "parent-id"
    sub = _EchoSubAgent(name="RecheckDeactivatedSub")
    sub._db_agent_id = "child-id"
    master.register_sub_agent(sub)

    async def no_relationships(_db, parent_ids, *, session=None):
        return dict.fromkeys(parent_ids, ())

    _use_real_authority(monkeypatch, relationship_snapshot=no_relationships)

    executor = ToolExecutor(
        tool_manager=master.tool_manager,
        memory_manager=master.memory_manager,
        agent_name=master.name,
        agent_id="parent-id",
    )
    tool_calls = [
        {
            "id": "tc_recheck_deactivated",
            "type": "function",
            "function": {"name": "RecheckDeactivatedSub", "arguments": json.dumps({"message": "go"})},
        }
    ]
    context = ExecutionContext(
        call_id=build_call_id("recheck_deactivated_parent"), stream=True, verbose=True, conversation_history=[]
    )

    with pytest.raises(InactiveSubAgentRelationshipError):
        async for _ in executor.execute(tool_calls=tool_calls, context=context, content=""):
            pass


@pytest.mark.asyncio
async def test_sub_agent_disabled_during_approval_wait_blocks_execution(monkeypatch):
    """A sub-agent detached mid-approval-wait must not dispatch after approval:
    the post-approval recheck raises a loud authority error and the child never runs."""
    get_approval_manager.cache_clear()
    try:
        master = Agent(name="ApprovalRaceMaster", description="t")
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
                    (ActiveSubAgentRelationship(child_id="child-id", child_name="ApprovalRaceSub", fingerprint="fp"),)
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
            user_id="auth0|approval-user",
        )

        events: list[Event] = []

        async def _drain() -> None:
            async for event in executor.execute(tool_calls=tool_calls, context=context, content=""):
                events.append(event)

        task = asyncio.create_task(_drain())
        try:
            for _ in range(200):
                required = [event for event in events if event.type == EventType.APPROVAL_REQUIRED]
                if required:
                    break
                await asyncio.sleep(0.01)
            assert required, "sub-agent dispatch must gate on approval before executing"
            await get_approval_manager().respond_to_approval(
                required[0].content["id"],
                ApprovalStatus.APPROVED,
                "auth0|approval-user",
            )
            await task
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        # The child never ran, and no APPROVAL_APPROVED was emitted (the recheck
        # fired before the approval event and aborted dispatch).
        assert sub.run_kwargs == {}
        assert not any(event.type == EventType.APPROVAL_APPROVED for event in events)
        assert reads["n"] >= 2, "the post-approval recheck must issue a second authority read"
        assert not any(event.type == EventType.END and event.call_id == "tc_approval_race" for event in events)
    finally:
        get_approval_manager.cache_clear()
