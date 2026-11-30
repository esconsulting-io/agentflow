"""A delegation chooses its sub-agent's model and reasoning effort, within what the workspace lets it run.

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

from app import agent_start_service as execution
from app.endpoints.detached_stream import agent_turn_http_response
from app.endpoints.shared import BaseAgentRequest
from framework.agents import shared_registry
from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.configuration_service import AgentConfigurationService
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.history_rebuilder import rebuild
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.batch.job_store import get_job
from framework.batch.processor import _approved_sub_agent_runner, _stored_sub_agent_arguments, process_sub_agent_job
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.tool_context import clear_context
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.exceptions import ToolExecutionError
from framework.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from framework.execution.runtime_context import RuntimeContext
from framework.first_party.model_council.tool import MemberConversation, _run_member_model_turn
from framework.llm.model_registry import (
    REASONING_EFFORT_ORDER,
    get_model_catalog_ids,
    get_model_spec,
    supports_json_schema_response_format,
)
from framework.llm.reasoning import ReasoningConfig, accepted_reasoning_efforts
from framework.models.approval_models import ApprovalConfig, ApprovalStatus
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services import ServiceRegistry, executable_approval
from framework.services.agent_chat_runtime import settle_conversation_run
from framework.services.approval_manager import get_approval_manager
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import build_execution_part_id, build_execution_response_part_id
from framework.services.response_write_fences import bind_response_root, standalone_conversation_writer
from framework.services.timeline_service import TimelineBuilder
from framework.tools.argument_locks import (
    FILLED_ARGUMENTS_KEY,
    ModelArgumentUnavailableError,
    chat_model_choices,
    resolve_chat_model_argument,
)
from framework.utils.kwargs_utils import build_call_id
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.utils.mock_services import MockLLMService
from tools.internal.list_models import list_models

pytestmark = [pytest.mark.integration, pytest.mark.database]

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
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
    return db


async def _chat(
    monkeypatch: pytest.MonkeyPatch,
    llm: _DelegatingLLM,
    *,
    composer_model: str | None = None,
    model_policy_overlay: dict[str, Any] | None = None,
    live_events: list[dict[str, Any]] | None = None,
) -> str:
    """Run one chat turn; with ``live_events``, stream it verbosely and collect every SSE event there."""
    db = await _bootstrapped(monkeypatch)
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None
    ServiceRegistry.register("llm_service", llm)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"model-choice-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
        runtime_model_policy_overlay=model_policy_overlay,
    )
    streamed = live_events is not None
    response = await execution.execute_agent_chat(
        request=BaseAgentRequest(
            message=_QUESTION,
            message_id=f"message_{uuid4().hex}",
            stream=streamed,
            verbose=streamed,
            model=composer_model,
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


async def test_a_delegation_runs_the_sub_agent_on_the_model_and_effort_it_names(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a delegation's ``model`` or ``reasoning_effort`` does not reach the child's LLM request, when the
    sub-agent call's END event, live or reloaded, stops reporting what was asked for beside its result, or
    when those requested values leak into the tool result the delegating agent reads."""
    effort = next(e for e in accepted_reasoning_efforts(get_model_spec(_CHOSEN_MODEL)) if e != "none")

    llm = _DelegatingLLM([{"model": _CHOSEN_MODEL, "reasoning_effort": effort}])
    live: list[dict[str, Any]] = []
    conversation_id = await _chat(monkeypatch, llm, composer_model=_PARENT_RUN_MODEL, live_events=live)

    assert llm.models["child"] == [_CHOSEN_MODEL]
    assert llm.child_reasoning == [ReasoningConfig(mode="effort", effort=effort)]
    (call_id,) = llm.delegation_ids
    requested = {"requested_model": _CHOSEN_MODEL, "requested_reasoning_effort": effort}
    db = await get_database()
    # Read as the tenant-scope timeline does, without the chatting user's grant.
    loaded = await db.get_conversation_timeline_data(
        conversation_id, user_id=canonical_test_user_id("timeline-reader"), run_limit=None, require_user_grant=False
    )
    assert loaded is not None
    reloaded = [
        event
        for message in TimelineBuilder(loaded.parts, metrics=[]).build()
        for event in message.get("unifiedEvents", [])
    ]
    for events in (live, reloaded):
        (end,) = [event for event in events if event["type"] == "end" and event["call_id"] == call_id]
        assert {key: end["content"][key] for key in requested} == requested
        assert end["content"]["result"] == "child done"
    assert json.loads(_tool_result(llm.root_requests[1], call_id)) == "child done"


def _unrunnable_model(runnable: tuple[str, ...]) -> str:
    return next(
        model
        for model in get_model_catalog_ids(agent_invocable=True)
        if supports_json_schema_response_format(model) and model not in runnable
    )


def _unaccepted_effort(model: str) -> str:
    accepted = accepted_reasoning_efforts(get_model_spec(model))
    return next(effort for effort in REASONING_EFFORT_ORDER if effort not in accepted)


@pytest.mark.parametrize("case", ["principal_disabled_model", "unaccepted_effort", "temperature", "include_reasoning"])
async def test_a_delegation_the_run_cannot_honour_is_refused_and_the_corrected_call_runs_unchanged(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Fails when a delegation naming a model the principal cannot run, an effort the model does not accept, or a
    caller-only control (``temperature``, ``include_reasoning``) runs the child (on a substitute or with the argument
    dropped) instead of returning a refusal that names the values it can use."""
    ordinary_child_model = await _ordinary_child_model(monkeypatch)
    assert ordinary_child_model != _CHOSEN_MODEL
    overlay = None
    if case == "principal_disabled_model":
        overlay = _overlay(disabled_models={_CHOSEN_MODEL})
        supplied: dict[str, Any] = {"model": _CHOSEN_MODEL}
        expected = [f"model '{_CHOSEN_MODEL}' cannot run this sub-agent", "Omit model to use the sub-agent's default"]
    elif case == "unaccepted_effort":
        effort = _unaccepted_effort(_CHOSEN_MODEL)
        supplied = {"model": _CHOSEN_MODEL, "reasoning_effort": effort}
        accepted = ", ".join(accepted_reasoning_efforts(get_model_spec(_CHOSEN_MODEL)))
        expected = [
            f"reasoning_effort '{effort}' cannot run this sub-agent on model '{_CHOSEN_MODEL}'",
            f"choose one of: {accepted}.",
        ]
    elif case == "temperature":
        supplied = {"temperature": 0.3}
        expected = ["does not accept 'temperature'", "Call it again without"]
    else:
        supplied = {"include_reasoning": False}
        expected = ["does not accept 'include_reasoning'", "Call it again without"]

    llm = _DelegatingLLM([supplied, {}])
    conversation_id = await _chat(monkeypatch, llm, model_policy_overlay=overlay)

    refused_id, accepted_id = llm.delegation_ids
    refusal = json.loads(_tool_result(llm.root_requests[1], refused_id))["error_message"]
    for fragment in expected:
        assert fragment in refusal
    if case == "principal_disabled_model":
        alternatives = refusal.split("choose one of: ", 1)[1].removesuffix(".").split(", ")
        assert _CHOSEN_MODEL not in alternatives
        assert ordinary_child_model in alternatives
    assert json.loads(_tool_result(llm.root_requests[2], accepted_id)) == "child done"
    # The refused call never reached the child: its only turn is the corrected call's.
    assert llm.models["child"] == [ordinary_child_model]
    requests = await _parts_by_call(conversation_id, "sub_agent_request")
    assert requests[accepted_id].input_data == {"message": _CHILD_QUERY, "blocking": True}


async def test_a_model_the_workspace_fixed_on_a_sub_agent_is_hidden_refused_and_filled(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when saving a sub-agent lock accepts an unlockable argument or a model the workspace has not enabled,
    or when the fixed model is still offered to the delegating agent, is overridden by a call that supplies one, or
    is not the model the child runs on and the call records as filled."""
    db = await _bootstrapped(monkeypatch)
    research = await db.get_agent_by_name("ResearchAgent")
    assert research is not None
    set_full_context_fixture(None, os.environ["TENANT"], canonical_test_user_id(f"admin-{uuid4().hex}"))
    try:
        with pytest.raises(ValueError, match=r"can fix only \['model', 'reasoning_effort'\]"):
            await AgentConfigurationService.update_agent(research.id, {"locked_arguments": {"voice": "candid"}})
        runnable = (await chat_model_choices()).models
        with pytest.raises(ValueError, match="is not enabled in this workspace"):
            await AgentConfigurationService.update_agent(
                research.id, {"locked_arguments": {"model": _unrunnable_model(runnable)}}
            )
        await AgentConfigurationService.update_agent(research.id, {"locked_arguments": {"model": _CHOSEN_MODEL}})

        llm = _DelegatingLLM([{"model": _PARENT_RUN_MODEL}, {}])
        conversation_id = await _chat(monkeypatch, llm)

        offered = {tool["function"]["name"]: tool["function"]["parameters"] for tool in llm.root_tools[0]}
        assert "model" not in offered["ResearchAgent"]["properties"]
        assert "reasoning_effort" in offered["ResearchAgent"]["properties"]
        refused_id, accepted_id = llm.delegation_ids
        assert "a workspace admin fixed this argument" in _tool_result(llm.root_requests[1], refused_id)
        assert llm.models["child"] == [_CHOSEN_MODEL]
        request = (await _parts_by_call(conversation_id, "sub_agent_request"))[accepted_id]
        assert request.extra_metadata[FILLED_ARGUMENTS_KEY] == {"model": _CHOSEN_MODEL}
        response = (await _parts_by_call(conversation_id, "sub_agent_response"))[accepted_id]
        assert response.extra_metadata["requested_model"] == _CHOSEN_MODEL
    finally:
        set_full_context_fixture(None, os.environ["TENANT"], canonical_test_user_id(f"admin-{uuid4().hex}"))
        await AgentConfigurationService.update_agent(research.id, {"locked_arguments": {}})
        clear_context()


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
    ("approved_edit", "child_model"),
    [
        ({"message": "approved", "temperature": 0.3}, None),
        ({"message": "approved", "model": _CHOSEN_MODEL}, _CHOSEN_MODEL),
        ({"message": "approved"}, None),
    ],
)
async def test_an_approver_edit_to_a_blocking_delegation_decides_the_child_model(
    owned_agent_runtime, monkeypatch, approved_edit: dict[str, Any], child_model: str | None
) -> None:
    """Fails when an approver's edit that adds ``temperature`` starts the sub-agent instead of failing as an invalid
    approval edit, when an edited ``model`` is not the model the child runs on, or when an approved call that names
    no model runs the child on the parent run's model."""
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
        if "temperature" in approved_edit:
            assert child.runs == []
            error = json.loads(result)
            assert error["error_type"] == "APPROVAL_ARGUMENT_VALIDATION"
            assert "does not accept 'temperature'" in error["error_message"]
        else:
            assert json.loads(result) == "ack: approved"
            (run,) = child.runs
            assert (run["model"], run["reasoning"], run["include_reasoning"]) == (child_model, None, None)
    finally:
        await ConversationService.delete_conversation(conv.id)
        get_approval_manager.cache_clear()


async def test_a_background_delegation_carries_its_effort_and_an_approver_edit_re_decides_it(
    owned_agent_runtime, monkeypatch
) -> None:
    """Fails when a background delegation's ``reasoning_effort`` is missing from the queued job, when the worker
    starts the child with the dispatch-time effort after an approver changed it, or when an approver edit that adds
    ``temperature`` starts the child."""
    configure_test_internal_proxy(monkeypatch)
    monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
    user_id = owned_agent_runtime.identity.user_id
    parent = Agent(name="BackgroundParent", description="t")
    child = _RecordingChild("BackgroundChild")
    parent.register_sub_agent(child)
    efforts = [e for e in accepted_reasoning_efforts(get_model_spec(_CHOSEN_MODEL)) if e != "none"]
    dispatched_effort, approved_effort = efforts[0], efforts[-1]
    assert dispatched_effort != approved_effort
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
        "model": _CHOSEN_MODEL,
        "reasoning_effort": dispatched_effort,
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
            assert (config["model"], ReasoningConfig.model_validate(config["reasoning"])) == (
                _CHOSEN_MODEL,
                ReasoningConfig(mode="effort", effort=dispatched_effort),
            )

            approved_ends: list[dict[str, Any]] = []
            for approved_edit in (
                {**dispatched_args, "temperature": 0.3},
                {**dispatched_args, "reasoning_effort": approved_effort},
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
                    runner_kwargs={"call_id": call_id, "model": config["model"], "reasoning": config["reasoning"]},
                    locked_arguments={},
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

                if "temperature" in approved_edit:
                    with pytest.raises(ToolExecutionError, match="does not accept 'temperature'"):
                        await _drain()
                    assert child.runs == []
                else:
                    await _drain()
        (run,) = child.runs
        assert (run["model"], run["reasoning"]) == (
            _CHOSEN_MODEL,
            ReasoningConfig(mode="effort", effort=approved_effort),
        )
        (approved_end,) = approved_ends
        assert (approved_end["requested_model"], approved_end["requested_reasoning_effort"]) == (
            _CHOSEN_MODEL,
            approved_effort,
        )
    finally:
        await ConversationService.delete_conversation(conv.id)


async def test_a_background_delegation_records_what_it_asked_for_on_its_saved_response(
    owned_agent_runtime, monkeypatch
) -> None:
    """Fails when a background delegation's queued job drops the ``model`` / ``reasoning_effort`` the call asked for,
    or when the worker's saved response stops recording them, the values the reloaded timeline END reports."""
    configure_test_internal_proxy(monkeypatch)
    user_id = owned_agent_runtime.identity.user_id
    parent = Agent(name="BackgroundRecorder", description="t")
    child = _RecordingChild("RecordedChild")
    parent.register_sub_agent(child)
    effort = next(e for e in accepted_reasoning_efforts(get_model_spec(_CHOSEN_MODEL)) if e != "none")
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
    arguments = {"message": "original", "blocking": False, "model": _CHOSEN_MODEL, "reasoning_effort": effort}
    executor = ToolExecutor(
        tool_manager=parent.tool_manager, memory_manager=parent.memory_manager, agent_name=parent.name
    )
    requested = {"requested_model": _CHOSEN_MODEL, "requested_reasoning_effort": effort}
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
            assert config["requested_arguments"] == {"model": _CHOSEN_MODEL, "reasoning_effort": effort}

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
                model=config["model"],
                reasoning=config["reasoning"],
                locked_arguments={},
                requested_arguments=config["requested_arguments"],
            )

        (run,) = child.runs
        assert run["model"] == _CHOSEN_MODEL
        response = (await _parts_by_call(conv.id, "sub_agent_response"))[call_id]
        assert {key: response.extra_metadata[key] for key in requested} == requested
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
