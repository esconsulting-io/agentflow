"""A delegation's model and reasoning are chosen by the calling code, never by tool-call arguments.

Chat turns run through the real chat endpoint implementation, tool executor, sub-agent dispatch and PostgreSQL with
only the LLM scripted. Approval edits run through the real tool executor or background worker runner, approval
manager and PostgreSQL, with the approved child's own turn recorded instead of sent to a provider.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.endpoints import execution
from app.endpoints.shared import BaseAgentRequest
from framework.agents import shared_registry
from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.history_rebuilder import rebuild
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.batch.processor import _approved_sub_agent_runner, _stored_sub_agent_arguments
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.tool_context import clear_context
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.exceptions import ToolExecutionError
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services import ServiceRegistry, executable_approval
from framework.services.agent_chat_runtime import settle_conversation_run
from framework.services.approval_manager import get_approval_manager
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import build_execution_part_id, build_execution_response_part_id
from framework.services.execution_service import ExecutionService
from framework.services.response_write_fences import bind_response_root, standalone_conversation_writer
from framework.utils.kwargs_utils import build_call_id
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.utils.mock_services import MockLLMService
from tools.internal.model_council import _run_member_model_turn

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]

_QUESTION = "Which of my accounts renew in the next 60 days?"
_CHILD_QUERY = "Find the accounts whose renewal date falls in the next 60 days."
_REFUSED_MODEL = "openai/gpt-5.4-mini"
_PARENT_RUN_MODEL = "openai/gpt-5.4"


def _newest_user_text(messages: list[dict]) -> str:
    content = [message for message in messages if message.get("role") == "user"][-1]["content"]
    return content if isinstance(content, str) else "\n".join(str(part.get("text", "")) for part in content)


class _DelegatingLLM(MockLLMService):
    """The root delegates to ResearchAgent once per scripted argument set, then answers; the child answers."""

    def __init__(self, delegations: list[dict[str, Any]]) -> None:
        super().__init__()
        self._delegations = delegations
        self.delegation_ids = [f"call_child_{uuid4().hex}" for _ in delegations]
        self.models: dict[str, list[str]] = {"root": [], "child": []}
        self.root_requests: list[list[dict]] = []

    async def create_chat_completion(self, *args, **kwargs):
        if kwargs.get("tools"):
            agent = "child" if _CHILD_QUERY in _newest_user_text(kwargs["messages"]) else "root"
            self.models[agent].append(kwargs["model"])
        return await super().create_chat_completion(*args, **kwargs)

    def _get_intelligent_response(self, messages, tools):
        if not tools:
            return "Account renewals", None  # conversation title
        if _CHILD_QUERY in _newest_user_text(messages):
            return "child done", None
        self.root_requests.append(messages)
        emitted = len(self.root_requests) - 1
        if emitted == len(self._delegations):
            return "root done", None
        assert "ResearchAgent" in {tool["function"]["name"] for tool in tools}
        arguments = json.dumps({"message": _CHILD_QUERY, "blocking": True, **self._delegations[emitted]})
        call = SimpleNamespace(
            id=self.delegation_ids[emitted], function=SimpleNamespace(name="ResearchAgent", arguments=arguments)
        )
        return None, [call]


def _tool_result(messages: list[dict], tool_call_id: str) -> str:
    (result,) = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == tool_call_id]
    return str(result["content"])


async def _chat(monkeypatch: pytest.MonkeyPatch, llm: _DelegatingLLM) -> str:
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
    ServiceRegistry.register("llm_service", llm)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"caller-only-controls-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
    )
    response = await execution._chat_with_agent_impl(
        request=BaseAgentRequest(message=_QUESTION, message_id=f"message_{uuid4().hex}", stream=False),
        id=agent.id,
        current_user=principal,
        credentials=None,
    )
    return response["conversation_id"]


@pytest.mark.parametrize(
    ("supplied", "refused_names"),
    [
        ({"model": _REFUSED_MODEL}, "'model'"),
        ({"model": None}, "'model'"),
        (
            {"reasoning": {"mode": "effort", "effort": "high"}, "include_reasoning": False},
            "'include_reasoning', 'reasoning'",
        ),
    ],
)
async def test_a_delegation_that_supplies_a_caller_only_control_is_refused_and_the_corrected_call_runs_unchanged(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
    supplied: dict[str, Any],
    refused_names: str,
) -> None:
    """Fails when a parent model that emits ``model``, ``reasoning`` or ``include_reasoning`` in a sub-agent call
    gets the sub-agent run (on the model it picked or with the argument dropped) instead of a refusal naming the
    argument, or when the corrected call no longer runs the sub-agent on the model an ordinary delegation uses."""
    baseline = _DelegatingLLM([{}])
    await _chat(monkeypatch, baseline)
    (ordinary_child_model,) = baseline.models["child"]
    assert ordinary_child_model != _REFUSED_MODEL

    llm = _DelegatingLLM([supplied, {}])
    conversation_id = await _chat(monkeypatch, llm)

    refused_id, accepted_id = llm.delegation_ids
    after_refusal, after_correction = llm.root_requests[1], llm.root_requests[2]
    refusal = _tool_result(after_refusal, refused_id)
    assert f"does not accept {refused_names}" in refusal
    assert "Call it again without" in refusal
    assert json.loads(_tool_result(after_correction, accepted_id)) == "child done"
    # The refused call never reached the child: its only turn is the corrected call's.
    assert llm.models["child"] == [ordinary_child_model]

    parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
    requests = {part.call_id: part for part in parts if part.part_type == "sub_agent_request"}
    assert requests[accepted_id].input_data == {"message": _CHILD_QUERY, "blocking": True}


class _RecordingChild(SubAgent):
    """A delegated child whose turns are recorded instead of sent to a provider."""

    def __init__(self, name: str, *, approval: bool = False):
        super().__init__(name=name, description="Records the delegations that reach it")
        if approval:
            self.approval_config = ApprovalConfig(timeout_seconds=30)
        self.runs: list[dict[str, Any]] = []

    async def run(self, input: str, **kwargs):  # type: ignore[override]
        self.runs.append({"input": input, **kwargs})
        yield Event.end(
            call_id=str(kwargs["call_id"]),
            result=f"ack: {input}",
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
        )


@asynccontextmanager
async def _parent_turn(owned_agent_runtime, conversation_id: str, call_id: str):
    async with standalone_conversation_writer(
        conversation_id=conversation_id,
        call_id=call_id,
        parent_call_id=None,
        user_id=owned_agent_runtime.identity.user_id,
        message_id=None,
        agent_id=owned_agent_runtime.identity.agent_id,
    ) as run:
        assert run is not None
        with bind_response_root(call_id):
            yield
            assert await settle_conversation_run(run_id=run.id, status="completed", error_info=None) is None


@pytest.mark.parametrize(
    ("approved_edit", "child_message"),
    [
        ({"message": "approved", "model": _REFUSED_MODEL}, None),
        ({"message": "approved", "reasoning": {"mode": "effort", "effort": "high"}}, None),
        ({"message": "approved"}, "approved"),
    ],
)
async def test_an_approver_edit_cannot_add_a_caller_only_control_to_a_blocking_delegation(
    owned_agent_runtime, monkeypatch, approved_edit: dict[str, Any], child_message: str | None
) -> None:
    """Fails when an approver's edited arguments that add ``model`` or ``reasoning`` start the sub-agent instead of
    failing the call as an invalid approval edit, or when an ordinary approved edit no longer runs the sub-agent on
    the parent run's model."""
    get_approval_manager.cache_clear()
    monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
    user_id = owned_agent_runtime.identity.user_id
    parent = Agent(name="ApprovalParent", description="t")
    child = _RecordingChild("ApprovalChild", approval=True)
    parent.register_sub_agent(child)
    conv = await ConversationService.create_conversation(
        title="Approval edit", owner_user_id=user_id, agent_id=owned_agent_runtime.identity.agent_id
    )
    context = ExecutionContext(
        call_id=build_call_id("approval_parent"),
        stream=True,
        verbose=True,
        conversation_id=conv.id,
        message_id="m_approval",
        conversation_history=[],
        user_id=user_id,
    )
    call_id = build_call_id("approval_child")
    tool_call = {
        "id": call_id,
        "type": "function",
        "function": {"name": child.name, "arguments": json.dumps({"message": "original"})},
    }
    executor = ToolExecutor(
        tool_manager=parent.tool_manager, memory_manager=parent.memory_manager, agent_name=parent.name
    )
    try:
        async with _parent_turn(owned_agent_runtime, conv.id, context.call_id):
            events: list[Event] = []
            async for event in executor.execute(
                tool_calls=[tool_call],
                context=context,
                content="",
                params=LLMCallOverrides(model=_PARENT_RUN_MODEL),
                request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
            ):
                events.append(event)
                if event.type is EventType.APPROVAL_REQUIRED:
                    await get_approval_manager().respond_to_approval(
                        event.content["id"], ApprovalStatus.APPROVED, user_id, modified_arguments=approved_edit
                    )
        result = _tool_result(context.conversation_history, call_id)
        if child_message is None:
            (refused_name,) = set(approved_edit) - {"message"}
            assert child.runs == []
            error = json.loads(result)
            assert error["error_type"] == "APPROVAL_ARGUMENT_VALIDATION"
            assert f"does not accept '{refused_name}'" in error["error_message"]
        else:
            assert json.loads(result) == f"ack: {child_message}"
            (run,) = child.runs
            assert (run["model"], run["reasoning"], run["include_reasoning"]) == (_PARENT_RUN_MODEL, None, None)
    finally:
        await ConversationService.delete_conversation(conv.id)
        get_approval_manager.cache_clear()


async def test_an_approver_edit_cannot_add_a_caller_only_control_to_a_background_delegation(
    owned_agent_runtime, monkeypatch
) -> None:
    """Fails when the background worker starts a sub-agent after an approver's edited arguments added ``model``."""
    monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
    user_id = owned_agent_runtime.identity.user_id
    child = _RecordingChild("BackgroundApprovalChild")
    conv = await ConversationService.create_conversation(
        title="Background approval edit", owner_user_id=user_id, agent_id=owned_agent_runtime.identity.agent_id
    )
    call_id = build_call_id("background_child")
    raw_args = json.dumps({"message": "original", "blocking": False})
    try:
        async with _parent_turn(owned_agent_runtime, conv.id, "parent"):
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conv.id,
                tool_name=child.name,
                part_type="sub_agent_request",
                input_data=json.loads(raw_args),
                parent_call_id="parent",
                root_call_id="parent",
                seq=await (await get_database()).reserve_conversation_part_seq_block(conv.id, 1),
            )
            with pytest.raises(ToolExecutionError, match="does not accept 'model'") as refused:
                async for event in _approved_sub_agent_runner(
                    sub_agent=child,
                    approval_config=ApprovalConfig(timeout_seconds=30),
                    tool_args=_stored_sub_agent_arguments(child, tool_name=child.name, raw_args=raw_args),
                    tool_call_id=call_id,
                    tool_name=child.name,
                    conversation_id=conv.id,
                    message_id=None,
                    parent_call_id="parent",
                    root_call_id="parent",
                    cancellation_token=asyncio.Event(),
                    runner_kwargs={"model": _PARENT_RUN_MODEL},
                    unattended=False,
                ):
                    if event.type == EventType.APPROVAL_REQUIRED:
                        await get_approval_manager().respond_to_approval(
                            event.content["id"],
                            ApprovalStatus.APPROVED,
                            user_id,
                            modified_arguments={"message": "approved", "blocking": False, "model": _REFUSED_MODEL},
                        )
        assert refused.value.error_type == "APPROVAL_ARGUMENT_VALIDATION"
        assert child.runs == []
        persisted = await (await get_database()).get_conversation_part(build_execution_part_id(conv.id, call_id))
        assert persisted.input_data == json.loads(raw_args)
    finally:
        await ConversationService.delete_conversation(conv.id)


async def test_a_council_member_runs_on_the_model_the_council_assigns_it(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the model council can no longer run each member on that member's own model."""
    register_runtime_catalog_modules()
    await bootstrap_tenant(await get_database())
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
    llm = MockLLMService(responses=["A grounded argument."])
    ServiceRegistry.register("llm_service", llm)
    set_full_context_fixture(
        bearer_token=None,
        tenant_id=os.environ["TENANT"],
        user_id=canonical_test_user_id(f"council-{uuid4().hex}"),
    )
    try:
        for member_model in (_REFUSED_MODEL, _PARENT_RUN_MODEL):
            llm.calls_made.clear()
            text, error = await _run_member_model_turn(
                model=member_model,
                message="Persona: Ada Lovelace.\n\nShould we ship on Friday?",
                conversation_id=None,
                message_id=None,
                parent_call_id=None,
                cancellation_token=None,
                memory_enabled=False,
            )
            assert (text, error) == ("A grounded argument.", None)
            assert {call["model"] for call in llm.calls_made} == {member_model}
    finally:
        clear_context()


async def test_a_stored_delegation_that_carries_a_caller_only_control_replays_as_it_was_sent(
    owned_agent_runtime,
) -> None:
    """Fails when a conversation whose stored sub-agent call carries ``model`` or ``reasoning`` no longer rebuilds
    into history, or rebuilds with different arguments than the call was sent with."""
    conv = await ConversationService.create_conversation(
        title="Stored delegation",
        owner_user_id=owned_agent_runtime.identity.user_id,
        agent_id=owned_agent_runtime.identity.agent_id,
    )
    call_id = build_call_id("stored_child")
    request_id = build_execution_part_id(conv.id, call_id)
    stored_arguments = {
        "message": _CHILD_QUERY,
        "model": _REFUSED_MODEL,
        "reasoning": {"mode": "effort", "effort": "high"},
        "blocking": True,
        "completion_mode": "automatic",
    }
    try:
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=build_call_id("stored_user"),
                conversation_id=conv.id,
                part_type="user",
                content=_QUESTION,
                seq=1,
            ),
            ConversationPartData(
                id=request_id,
                conversation_id=conv.id,
                tool_name="ResearchAgent",
                part_type="sub_agent_request",
                input_data=stored_arguments,
                call_id=call_id,
                parent_call_id="stored_root",
                root_call_id="stored_root",
                seq=2,
                status="completed",
            ),
            ConversationPartData(
                id=build_execution_response_part_id(request_id),
                conversation_id=conv.id,
                tool_name="ResearchAgent",
                part_type="sub_agent_response",
                call_id=call_id,
                parent_call_id="stored_root",
                root_call_id="stored_root",
                output_data={"result": "child done"},
                status="completed",
                seq=3,
            ),
        )

        history = await rebuild(conv.id)

        (replayed,) = [call for message in history for call in message.get("tool_calls") or []]
        assert replayed["id"] == call_id
        assert json.loads(replayed["function"]["arguments"]) == stored_arguments
        assert json.loads(_tool_result(history, call_id)) == {"result": "child done"}
    finally:
        await ConversationService.delete_conversation(conv.id)
