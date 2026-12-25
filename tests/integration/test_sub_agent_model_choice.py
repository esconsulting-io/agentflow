"""Delegated agents use their own model and reasoning configuration.

Chat turns run through the real chat endpoint implementation, tool executor, sub-agent dispatch, tenant model policy
and PostgreSQL with only the LLM scripted. Approval edits and background dispatch run through the real tool executor
or background worker runner, approval manager and PostgreSQL, with the child's own turn recorded instead of sent to a
provider.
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

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.app import agent_chat_execution
from agentflow_core.app.endpoints.detached_stream import agent_turn_http_response
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.batch.job_store import get_job
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bundled.tools.internal.list_models import list_models
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_rebuilder import rebuild
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.first_party.model_council.tool import MemberConversation, _run_member_model_turn
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import Event, EventType, ExecutionContext
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.tools import executable_approval
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.argument_locks import (
    ModelArgumentUnavailableError,
    chat_model_choices,
    resolve_chat_model_argument,
)
from agentflow_core.utils.kwargs_utils import build_call_id
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.background_execution import (
    _approved_sub_agent_runner,
    _stored_sub_agent_arguments,
    process_sub_agent_job,
)
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("platform_credentials")]


_QUESTION = "Which of my accounts renew in the next 60 days?"
_CHILD_QUERY = "Find the accounts whose renewal date falls in the next 60 days."
_CHOSEN_MODEL = "openai/gpt-5.4-mini"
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
        self.child_reasoning: list[Any] = []
        self.root_requests: list[list[dict]] = []
        self.root_tools: list[list[dict]] = []

    async def create_chat_completion(self, *args, **kwargs):
        if kwargs.get("tools"):
            agent = "child" if _CHILD_QUERY in _newest_user_text(kwargs["messages"]) else "root"
            self.models[agent].append(kwargs["model"])
            if agent == "child":
                self.child_reasoning.append(kwargs.get("reasoning"))
            else:
                self.root_tools.append(kwargs["tools"])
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


def _overlay(*, disabled_models: set[str]) -> dict[str, Any]:
    return RuntimeModelPolicyOverlay(disabled_models=frozenset(disabled_models)).to_payload()


async def _bootstrapped(monkeypatch: pytest.MonkeyPatch) -> Any:
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    return db


async def _chat(
    monkeypatch: pytest.MonkeyPatch,
    llm: _DelegatingLLM,
    *,
    composer_model: str | None = None,
    composer_reasoning: ReasoningConfig | None = None,
    model_policy_overlay: dict[str, Any] | None = None,
    live_events: list[dict[str, Any]] | None = None,
) -> str:
    """Run one chat turn; with ``live_events``, stream it verbosely and collect every SSE event there."""
    db = await _bootstrapped(monkeypatch)
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    ServiceRegistry.register("llm_service", llm)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"model-choice-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
        runtime_model_policy_overlay=model_policy_overlay,
    )
    streamed = live_events is not None
    response = await agent_chat_execution.execute_agent_chat(
        request=BaseAgentRequest(
            message=_QUESTION,
            message_id=f"message_{uuid4().hex}",
            stream=streamed,
            verbose=streamed,
            model=composer_model,
            reasoning=composer_reasoning,
        ),
        id=agent.id,
        current_user=principal,
        credentials=None,
        delivery=agent_turn_http_response,
    )
    if live_events is None:
        return response["conversation_id"]
    frames = [chunk.decode() if isinstance(chunk, bytes) else chunk async for chunk in response.body_iterator]
    live_events.extend(json.loads(line[6:]) for line in "".join(frames).splitlines() if line.startswith("data: {"))
    (accepted,) = [event for event in live_events if event["type"] == "stream_accepted"]
    return accepted["content"]["conversation_id"]


async def _parts_by_call(conversation_id: str, part_type: str) -> dict[str, Any]:
    parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
    return {part.call_id: part for part in parts if part.part_type == part_type}


async def _ordinary_child_model(monkeypatch: pytest.MonkeyPatch) -> str:
    baseline = _DelegatingLLM([{}])
    await _chat(monkeypatch, baseline)
    (child_model,) = baseline.models["child"]
    return child_model


async def test_delegation_uses_child_configuration_despite_parent_model_and_retired_locks(
    requires_database: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The actual child LLM request uses its saved settings; stale locks neither disable nor override it."""
    db = await _bootstrapped(monkeypatch)
    research = await AgentDefinitionStore(db).get_agent_by_name("ResearchAgent")
    assert research is not None
    saved_config = research.llm_config.copy()
    saved_metadata = research.metadata
    effort = "high"
    try:
        await AgentCatalogStore(db).update_agent(
            research.id,
            {
                "llm_config": {"model": _CHOSEN_MODEL, "reasoning": {"mode": "effort", "effort": effort}},
                "metadata": {
                    **(saved_metadata or {}),
                    "locked_arguments": {"model": _PARENT_RUN_MODEL, "reasoning_effort": "low"},
                    "system_agent_overridden_fields": ["llm_config"],
                },
            },
        )
        llm = _DelegatingLLM([{}])
        conversation_id = await _chat(
            monkeypatch,
            llm,
            composer_model=_PARENT_RUN_MODEL,
            composer_reasoning=ReasoningConfig(mode="effort", effort="low"),
        )
        assert llm.models["child"] == [_CHOSEN_MODEL]
        assert llm.child_reasoning == [ReasoningConfig(mode="effort", effort=effort)]
        offered = {tool["function"]["name"]: tool["function"]["parameters"] for tool in llm.root_tools[0]}
        assert "model" not in offered["ResearchAgent"]["properties"]
        assert "reasoning_effort" not in offered["ResearchAgent"]["properties"]
        response = (await _parts_by_call(conversation_id, "sub_agent_response"))[llm.delegation_ids[0]]
        assert "requested_model" not in response.extra_metadata
        assert "requested_reasoning_effort" not in response.extra_metadata
    finally:
        await AgentCatalogStore(db).update_agent(research.id, {"llm_config": saved_config, "metadata": saved_metadata})


@pytest.mark.parametrize(
    "argument,value",
    [("model", _CHOSEN_MODEL), ("reasoning_effort", "high"), ("temperature", 0.3), ("include_reasoning", False)],
)
async def test_delegation_rejects_model_controls_before_running_the_child(
    requires_database: str,
    monkeypatch: pytest.MonkeyPatch,
    argument: str,
    value: Any,
) -> None:
    ordinary_child_model = await _ordinary_child_model(monkeypatch)
    llm = _DelegatingLLM([{argument: value}, {}])
    await _chat(monkeypatch, llm)
    refused_id, accepted_id = llm.delegation_ids
    refusal = json.loads(_tool_result(llm.root_requests[1], refused_id))["error_message"]
    assert f"does not accept '{argument}'" in refusal
    assert json.loads(_tool_result(llm.root_requests[2], accepted_id)) == "child done"
    assert llm.models["child"] == [ordinary_child_model]


def test_agent_authoring_rejects_retired_delegation_settings() -> None:
    from pydantic import ValidationError

    from agentflow_core.app.endpoints.agents import AgentCreateRequest, AgentUpdateRequest

    for request, values in (
        (AgentCreateRequest, {"name": "Research", "description": "Research tasks"}),
        (AgentUpdateRequest, {}),
    ):
        with pytest.raises(ValidationError, match="locked_arguments"):
            request(**values, locked_arguments={"model": _CHOSEN_MODEL})


async def test_list_models_lists_exactly_the_chat_models_a_model_argument_accepts_for_a_narrowed_principal(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when list_models offers a chat model the principal's narrowed policy refuses, or omits one a model
    argument accepts, so the agent's options and the validation disagree."""
    await _bootstrapped(monkeypatch)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"list-models-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
        runtime_model_policy_overlay=_overlay(disabled_models={_CHOSEN_MODEL}),
    )
    set_full_context_fixture(None, os.environ["TENANT"], principal.user_id, auth_principal=principal)
    try:
        listed = await list_models(kind="chat")
        ids = [entry["id"] for entry in listed["models"]]
        assert ids
        assert _CHOSEN_MODEL not in ids
        default = (await chat_model_choices()).default
        assert [entry["id"] for entry in listed["models"] if entry["is_default"]] == ([default] if default else [])
        assert default is None or default in ids
        assert min(entry["relative_cost"] for entry in listed["models"] if entry["relative_cost"]) == 1.0
        for model in ids:
            resolved = await resolve_chat_model_argument(model, argument="model", tool_name="t", purpose="run")
            assert resolved.model == model
        with pytest.raises(ModelArgumentUnavailableError) as refused:
            await resolve_chat_model_argument(_CHOSEN_MODEL, argument="model", tool_name="t", purpose="run")
        assert list(refused.value.alternatives or ()) == ids
    finally:
        clear_context()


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
    "approved_edit",
    [
        {"message": "approved", "temperature": 0.3},
        {"message": "approved", "model": _CHOSEN_MODEL},
        {"message": "approved", "reasoning_effort": "high"},
        {"message": "approved"},
    ],
)
async def test_approval_cannot_override_child_model_or_reasoning(
    owned_agent_runtime, monkeypatch, approved_edit: dict[str, Any]
) -> None:
    """Approvals reject runtime model controls before starting a child; normal handoff edits remain supported."""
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
            async for event in executor.execute(
                tool_calls=[tool_call],
                context=context,
                content="",
                params=LLMCallOverrides(model=_PARENT_RUN_MODEL),
                request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
            ):
                if event.type is EventType.APPROVAL_REQUIRED:
                    await get_approval_manager().respond_to_approval(
                        event.content["id"], ApprovalStatus.APPROVED, user_id, modified_arguments=approved_edit
                    )
        result = _tool_result(context.conversation_history, call_id)
        if len(approved_edit) > 1:
            assert child.runs == []
            error = json.loads(result)
            assert error["error_type"] == "APPROVAL_ARGUMENT_VALIDATION"
            argument = next(key for key in approved_edit if key != "message")
            assert f"does not accept '{argument}'" in error["error_message"]
        else:
            assert json.loads(result) == "ack: approved"
            (run,) = child.runs
            assert (run["model"], run["reasoning"], run["include_reasoning"]) == (None, None, None)
    finally:
        await ConversationService.delete_conversation(conv.id)
        get_approval_manager.cache_clear()


async def test_background_approval_keeps_child_model_and_reasoning_agent_owned(
    owned_agent_runtime, monkeypatch
) -> None:
    """Background approvals cannot introduce model or reasoning overrides."""
    configure_test_internal_proxy(monkeypatch)
    monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
    user_id = owned_agent_runtime.identity.user_id
    parent = Agent(name="BackgroundParent", description="t")
    child = _RecordingChild("BackgroundChild")
    parent.register_sub_agent(child)
    conv = await ConversationService.create_conversation(
        title="Background effort", owner_user_id=user_id, agent_id=owned_agent_runtime.identity.agent_id
    )
    context = ExecutionContext(
        call_id=build_call_id("background_parent"),
        stream=True,
        verbose=True,
        conversation_id=conv.id,
        message_id="m_background",
        conversation_history=[],
        user_id=user_id,
    )
    call_id = build_call_id("background_child")
    dispatched_args = {
        "message": "original",
        "blocking": False,
    }
    executor = ToolExecutor(
        tool_manager=parent.tool_manager, memory_manager=parent.memory_manager, agent_name=parent.name
    )
    try:
        async with _parent_turn(owned_agent_runtime, conv.id, context.call_id):
            async for _event in executor.execute(
                tool_calls=[
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": child.name, "arguments": json.dumps(dispatched_args)},
                    }
                ],
                context=context,
                content="",
                params=LLMCallOverrides(model=_PARENT_RUN_MODEL),
                request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
            ):
                pass
            handle = json.loads(_tool_result(context.conversation_history, call_id))
            job = await get_job(handle["task_id"])
            assert job is not None
            config = job["metadata"]["config"]
            assert "model" not in config
            assert "reasoning" not in config

            approved_ends: list[dict[str, Any]] = []
            for approved_edit in (
                {**dispatched_args, "temperature": 0.3},
                {**dispatched_args, "model": _CHOSEN_MODEL},
                {**dispatched_args, "reasoning_effort": "high"},
                {**dispatched_args, "message": "approved"},
            ):
                runner = _approved_sub_agent_runner(
                    sub_agent=child,
                    approval_config=ApprovalConfig(timeout_seconds=30),
                    tool_args=_stored_sub_agent_arguments(
                        child, tool_name=child.name, raw_args=json.dumps(dispatched_args)
                    ),
                    tool_call_id=call_id,
                    tool_name=child.name,
                    conversation_id=conv.id,
                    message_id=None,
                    parent_call_id=context.call_id,
                    root_call_id=context.call_id,
                    cancellation_token=asyncio.Event(),
                    runner_kwargs={"call_id": call_id},
                    unattended=False,
                )

                async def _drain(runner=runner, approved_edit=approved_edit) -> None:
                    async for event in runner:
                        if event.type == EventType.END and event.call_id == call_id:
                            approved_ends.append(event.content)
                        if event.type == EventType.APPROVAL_REQUIRED:
                            await get_approval_manager().respond_to_approval(
                                event.content["id"],
                                ApprovalStatus.APPROVED,
                                user_id,
                                modified_arguments=approved_edit,
                            )

                if set(approved_edit) - {"message", "blocking"}:
                    with pytest.raises(ToolExecutionError, match="does not accept"):
                        await _drain()
                    assert child.runs == []
                else:
                    await _drain()
        (run,) = child.runs
        assert (run["model"], run["reasoning"]) == (None, None)
        (approved_end,) = approved_ends
        assert "requested_model" not in approved_end
        assert "requested_reasoning_effort" not in approved_end
    finally:
        await ConversationService.delete_conversation(conv.id)


async def test_background_delegation_does_not_restore_retired_model_requests(owned_agent_runtime, monkeypatch) -> None:
    """Queued delegation and its persisted result carry no second model/reasoning configuration."""
    configure_test_internal_proxy(monkeypatch)
    user_id = owned_agent_runtime.identity.user_id
    parent = Agent(name="BackgroundRecorder", description="t")
    child = _RecordingChild("RecordedChild")
    parent.register_sub_agent(child)
    conv = await ConversationService.create_conversation(
        title="Background request", owner_user_id=user_id, agent_id=owned_agent_runtime.identity.agent_id
    )
    context = ExecutionContext(
        call_id=build_call_id("background_recorder"),
        stream=True,
        verbose=True,
        conversation_id=conv.id,
        message_id="m_background_request",
        conversation_history=[],
        user_id=user_id,
    )
    call_id = build_call_id("recorded_child")
    arguments = {"message": "original", "blocking": False}
    executor = ToolExecutor(
        tool_manager=parent.tool_manager, memory_manager=parent.memory_manager, agent_name=parent.name
    )
    try:
        async with _parent_turn(owned_agent_runtime, conv.id, context.call_id):
            async for _event in executor.execute(
                tool_calls=[
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": child.name, "arguments": json.dumps(arguments)},
                    }
                ],
                context=context,
                content="",
                params=LLMCallOverrides(model=_PARENT_RUN_MODEL),
                request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
            ):
                pass
            job_id = json.loads(_tool_result(context.conversation_history, call_id))["task_id"]
            job = await get_job(job_id)
            assert job is not None
            config = job["metadata"]["config"]
            assert "requested_arguments" not in config
            assert "model" not in config
            assert "reasoning" not in config

            await process_sub_agent_job(
                job_id,
                sub_agent=child,
                raw_args=config["raw_args"],
                tool_call_id=config["tool_call_id"],
                tool_name=config["tool_name"],
                conversation_id=config["conversation_id"],
                message_id=config["message_id"],
                parent_call_id=config["parent_call_id"],
                root_call_id=config["root_call_id"],
                scoped_history=config["scoped_history"],
                depth=config["depth"],
                initial_seq=config["initial_seq"],
                seq_block_end=config["seq_block_end"],
            )

        (run,) = child.runs
        assert run["model"] is None
        assert run["reasoning"] is None
        response = (await _parts_by_call(conv.id, "sub_agent_response"))[call_id]
        assert "requested_model" not in response.extra_metadata
        assert "requested_reasoning_effort" not in response.extra_metadata
    finally:
        await ConversationService.delete_conversation(conv.id)


async def test_a_council_member_runs_on_the_model_the_council_assigns_it(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the model council can no longer run each member on that member's own model."""
    await _bootstrapped(monkeypatch)
    llm = MockLLMService(responses=["A grounded argument."])
    ServiceRegistry.register("llm_service", llm)
    owner = canonical_test_user_id(f"council-{uuid4().hex}")
    set_full_context_fixture(bearer_token=None, tenant_id=os.environ["TENANT"], user_id=owner)
    conversation = await ConversationService.create_conversation(title="Council member history", owner_user_id=owner)
    root_id = f"council_root_{uuid4().hex}"
    try:
        async with standalone_conversation_writer(
            conversation_id=conversation.id,
            call_id=root_id,
            parent_call_id=None,
            user_id=owner,
            message_id=None,
            agent_id=None,
        ) as run:
            assert run is not None
            for member_model in (_CHOSEN_MODEL, _PARENT_RUN_MODEL):
                member = MemberConversation(root_call_id=root_id)
                llm.calls_made.clear()
                for message in (
                    "Persona: Ada Lovelace. Should we ship on Friday?",
                    "Consider a staged rollout instead.",
                ):
                    text, error = await _run_member_model_turn(
                        conversation=member,
                        model=member_model,
                        message=message,
                        conversation_id=conversation.id,
                        message_id=None,
                        parent_call_id=root_id,
                        cancellation_token=None,
                        memory_enabled=False,
                    )
                    assert (text, error) == ("A grounded argument.", None)
                assert {call["model"] for call in llm.calls_made} == {member_model}
                assert [message["role"] for message in member.history] == ["user", "assistant", "user", "assistant"]
                second_request = llm.calls_made[-1]["messages"]
                assert sum(message.get("content") == "A grounded argument." for message in second_request) == 1
            assert await settle_conversation_run(run_id=run.id, status="completed") is None
    finally:
        clear_context()


async def test_a_stored_delegation_that_carries_a_retired_argument_replays_as_it_was_sent(
    owned_agent_runtime,
) -> None:
    """Fails when a conversation whose stored sub-agent call carries ``temperature`` or ``reasoning`` (arguments the
    tool schema no longer declares) no longer rebuilds into history, or rebuilds with different arguments."""
    conv = await ConversationService.create_conversation(
        title="Stored delegation",
        owner_user_id=owned_agent_runtime.identity.user_id,
        agent_id=owned_agent_runtime.identity.agent_id,
    )
    call_id = build_call_id("stored_child")
    request_id = build_execution_part_id(conv.id, call_id)
    stored_arguments = {
        "message": _CHILD_QUERY,
        "model": _CHOSEN_MODEL,
        "reasoning_effort": "high",
        "temperature": 0.4,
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
