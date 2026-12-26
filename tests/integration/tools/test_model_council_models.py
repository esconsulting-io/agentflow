"""The models a ``model_council`` call seats, and the workspace default council models behind them.

Real PostgreSQL tenant, bootstrap, tenant model policy, tool argument locks, filled-argument recording and the
``/api/v1/llm/config`` endpoints. Two boundaries are substituted: the LLM service the tool calls for casting,
synthesis and ballots (it records the model of every request) and ``ModelCouncilAgent.execute_as_tool``, one member
turn (it records the model each member ran on). Platform keys exist for OpenAI and Anthropic only unless a test adds
more.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import re
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bundled.agents.model_council_agent import MODEL_COUNCIL_AGENT_NAME, ModelCouncilAgent
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.first_party.model_council.personas import COUNCIL_ROSTER
from agentflow_core.first_party.model_council.tool import model_council
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import ReasoningConfig, background_reasoning_for_model
from agentflow_core.llm.tenant_resolution import chat_model_waterfall
from agentflow_core.models.executable import Event, EventMetadata, EventType
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.fast_child import create_fast_child
from tests.fixtures.provider_model_listing import install_provider_model_listing
from tests.fixtures.tenant_model_policy import use_platform_provider_keys
from tests.integration.test_html_canvas_persistence import _OWNER, _canvas_writer
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.prepared_catalog("OPENAI_API_KEY", "ANTHROPIC_API_KEY"),
]

# The list migration 0369 seeds into a freshly migrated tenant, whose model settings enable the whole previous pool.
_SEEDED_DEFAULT = [
    "anthropic/claude-opus-4-6",
    "openai/gpt-5.5",
    "xai/grok-4",
    "gemini/gemini-3.1-pro-preview",
    "anthropic/claude-sonnet-4-5-20250929",
]
_SYNTHESIS = "The council recommends shipping."


class _ScriptedLLM:
    """The tool's LLM service: casting answers with one roster persona per requested member, synthesis with one
    chunk, and a ballot with the ``vote`` scripted for the voting model. ``fail`` names the call (``"casting"`` or
    ``"synthesis"``) whose request raises."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.fail: str | None = None
        # The ``vote`` each model's ballot call answers with; an exception is raised by the request instead.
        self.ballots: dict[str, Any] = {}

    async def create_chat_completion(self, **kwargs: Any) -> Any:
        response_format = kwargs.get("response_format") or {}
        if response_format.get("json_schema", {}).get("name") == "model_council_vote":
            call = "vote"
        else:
            call = "synthesis" if kwargs["stream"] else "casting"
        self.requests.append({"call": call, "model": kwargs["model"], "reasoning": kwargs["reasoning"]})
        if self.fail == call:
            raise RuntimeError(f"{call} provider outage")
        if call == "vote":
            ballot = self.ballots[kwargs["model"]]
            if isinstance(ballot, Exception):
                raise ballot
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"vote": ballot})))]
            )
        if call == "casting":
            size = int(re.search(r"Pick exactly (\d+) council members", kwargs["messages"][0]["content"]).group(1))
            cast = [
                {"name": COUNCIL_ROSTER[i], "pov": f"view {i}", "deliberation_style": "balanced"} for i in range(size)
            ]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"cast": cast})))]
            )

        async def chunks():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=_SYNTHESIS))])

        return chunks()


class _Council:
    def __init__(self, tenant: str, conversation_id: str, available: list[str], llm: _ScriptedLLM) -> None:
        self.tenant = tenant
        self.conversation_id = conversation_id
        # The tenant's strict-JSON-schema chat models in waterfall order.
        self.available = available
        self.llm = llm
        self.member_models: list[str] = []
        self.member_messages: list[str] = []

    async def run(self, arguments: dict[str, Any]) -> list[Event]:
        turn = (self.conversation_id, RealTestDataFactory.create_unique_id("msg"))
        async with _canvas_writer(self.tenant, turn) as (root_call_id, agent_id):
            runtime = build_tool_runtime_context(
                call_id=RealTestDataFactory.create_unique_id("council-call"),
                parent_call_id=root_call_id,
                root_call_id=root_call_id,
                conversation_id=self.conversation_id,
                message_id=turn[1],
                tenant_id=self.tenant,
                agent_id=agent_id,
                user_id=_OWNER,
            )
            return [event async for event in model_council.get().run(arguments, runtime=runtime)]

    async def artifacts(self) -> list[Any]:
        async with tenant_context(self.tenant):
            return await ArtifactService.get_artifacts_by_conversation(self.conversation_id)


@pytest_asyncio.fixture
async def council(processing_tenant, monkeypatch) -> AsyncIterator[_Council]:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    install_provider_model_listing(monkeypatch, {})
    db = await get_database()
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    conversation = await ConversationService.create_conversation(
        title="council models", owner_user_id=_OWNER, agent_id=agent.id
    )
    policy = await get_tenant_llm_service().get_model_policy(processing_tenant)
    llm = _ScriptedLLM()
    runtime = _Council(
        processing_tenant, conversation.id, chat_model_waterfall(policy, (), require_json_schema=True), llm
    )

    async def member_turn(_agent: Any, **kwargs: Any):
        runtime.member_models.append(kwargs["model"])
        runtime.member_messages.append(kwargs["message"])
        yield Event(
            type=EventType.END,
            call_id=RealTestDataFactory.create_unique_id("member"),
            parent_call_id=kwargs["parent_call_id"],
            content={"result": f"An argument from {kwargs['model']}."},
            metadata=EventMetadata(),
        )

    monkeypatch.setitem(ServiceRegistry._services, "llm_service", llm)
    monkeypatch.setattr(ModelCouncilAgent, "execute_as_tool", member_turn)
    try:
        yield runtime
    finally:
        await drain_background_tasks(timeout=10)


def _terminal(events: list[Event], event_type: EventType) -> Event:
    (terminal,) = [event for event in events if event.type == event_type and event.parent_call_id is not None]
    return terminal


def _result(events: list[Event]) -> dict[str, Any]:
    (result,) = [
        event.content
        for event in events
        if event.type == EventType.DELTA
        and isinstance(event.content, dict)
        and event.content.get("type") in {"model_council_result", "model_council_partial"}
    ]
    return result


async def _configure_moderator(model: str, reasoning: ReasoningConfig) -> None:
    """Store ``model`` and ``reasoning`` in the Council Member agent's ``llm_config``."""
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE agents SET llm_config = CAST(CAST(llm_config AS jsonb) || CAST(:patch AS jsonb) AS json) "
                "WHERE name = :name"
            ),
            {
                "patch": json.dumps({"model": model, "reasoning": reasoning.model_dump(mode="json")}),
                "name": MODEL_COUNCIL_AGENT_NAME,
            },
        )
        await session.commit()


async def test_agent_given_models_seat_one_member_each_and_the_agent_model_moderates(council: _Council) -> None:
    """Fails when a given model is skipped, repeated, reordered or replaced, when the artifact does not record each
    member's model, or when casting and synthesis run on anything but the Council Member agent's resolved model
    (its configured model, else the tenant waterfall's first JSON-schema model) with the agent's resolved reasoning
    (with none configured, the model's catalog default)."""
    models = council.available[1:4]
    assert len(set(models)) == 3

    events = await council.run({"question": "Should we ship?", "models": models, "rounds": 1})

    assert council.member_models == models
    (artifact,) = await council.artifacts()
    assert [member["model"] for member in artifact.content["cast"]] == models
    assert [turn["model"] for turn in artifact.content["turns"]] == models
    assert artifact.content["synthesis"] == _SYNTHESIS
    assert not {"ballot_type", "options", "votes", "tally", "answer"} & set(artifact.content)
    assert _result(events)["type"] == "model_council_result"
    moderator = council.available[0]
    assert get_model_spec(moderator).reasoning.default_effort is not None
    catalog_default = ReasoningConfig(mode="enabled")
    assert council.llm.requests == [
        {"call": "casting", "model": moderator, "reasoning": catalog_default},
        {"call": "synthesis", "model": moderator, "reasoning": catalog_default},
    ]


async def test_size_mismatch_and_unavailable_models_are_refused_before_anything_runs(council: _Council) -> None:
    """Fails when a council_size that differs from len(models), or a model the tenant cannot run, is accepted,
    replaced by another model, reaches an LLM, or leaves an artifact behind."""
    mismatch = _terminal(
        await council.run({"question": "Q", "models": council.available[:2], "council_size": 3}), EventType.ERROR
    )
    assert (mismatch.content["error_type"], mismatch.content["retryable"]) == ("VALIDATION_ERROR", False)
    assert mismatch.content["error_message"] == (
        "council_size 3 does not match the 2 models given; omit council_size to seat one member per model."
    )

    unavailable = _terminal(
        await council.run({"question": "Q", "models": [council.available[0], "xai/grok-4"]}), EventType.ERROR
    )
    assert unavailable.content["error_type"] == "VALIDATION_ERROR"
    assert unavailable.content["error_message"].startswith("models 'xai/grok-4' cannot sit on the Model Council: ")

    assert council.llm.requests == []
    assert council.member_models == []
    assert await council.artifacts() == []


@pytest.mark.parametrize("failing_call", ["casting", "synthesis"])
async def test_moderator_failure_names_its_model_and_tries_no_other(council: _Council, failing_call: str) -> None:
    """Fails when a casting or synthesis failure falls through to another model, when a moderator call does not
    send the agent's configured reasoning, or when the error the agent and the artifact receive does not name the
    Council Member agent's configured model."""
    configured = next(
        model
        for model in reversed(council.available)
        if get_model_spec(model).reasoning is not None and "low" in get_model_spec(model).reasoning.supported_efforts
    )
    reasoning = ReasoningConfig(mode="effort", effort="low")
    await _configure_moderator(configured, reasoning)
    council.llm.fail = failing_call

    events = await council.run({"question": "Q", "models": council.available[:2], "rounds": 1})

    assert [(request["model"], request["reasoning"]) for request in council.llm.requests] == (
        [(configured, reasoning)] if failing_call == "casting" else [(configured, reasoning)] * 2
    )
    result = _result(events)
    assert result["type"] == "model_council_partial"
    assert result["error"].startswith(
        f"Model Council {failing_call} failed on model '{configured}': {failing_call} provider outage"
    )
    (artifact,) = await council.artifacts()
    assert artifact.state["stream_status"] == "error"


@pytest.mark.parametrize(
    ("ballot_type", "options", "ballots", "abstention_errors", "counts", "winners", "answer"),
    [
        pytest.param(
            None,
            ["Ship", "Wait"],
            ["Ship", RuntimeError("ballot provider outage"), "Ship"],
            {1: "ballot provider outage"},
            [2, 0],
            ["Ship"],
            "Model Council vote result: Ship. Tally: Ship: 2, Wait: 0",
            id="single_choice_by_default",
        ),
        pytest.param(
            "single_choice",
            ["Ship", "Wait"],
            ["Ship", "Wait", "Maybe"],
            {2: "vote must be one exact ballot option"},
            [1, 1],
            ["Ship", "Wait"],
            "Model Council vote result: tie between Ship, Wait. Tally: Ship: 1, Wait: 1",
            id="single_choice_tie",
        ),
        pytest.param(
            "multi_choice",
            ["Ship", "Wait", "Pilot"],
            [["Ship", "Pilot"], ["Pilot"], ["Pilot", "Pilot"]],
            {2: "vote contains duplicate options"},
            [1, 0, 2],
            ["Pilot"],
            "Model Council vote result: Pilot. Tally: Ship: 1, Wait: 0, Pilot: 2",
            id="multi_choice",
        ),
    ],
)
async def test_a_vote_collects_one_ballot_per_member_on_its_own_model_and_tallies_them(
    council: _Council,
    ballot_type: str | None,
    options: list[str],
    ballots: list[Any],
    abstention_errors: dict[int, str],
    counts: list[int],
    winners: list[str],
    answer: str,
) -> None:
    """Fails when a vote runs a synthesis, casts a ballot on anything but the voting member's seated model with
    that model's background reasoning, counts a failed or off-ballot answer, miscounts a multi-choice ballot, or
    stores or returns anything but the seat-ordered votes, the tally and the ballot it ran on."""
    models = council.available[:3]
    council.llm.ballots = dict(zip(models, ballots, strict=True))
    arguments = {"question": "Which path?", "models": models, "rounds": 1, "judgment_type": ["vote"]}
    if ballot_type is not None:
        arguments["ballot_type"] = ballot_type

    events = await council.run({**arguments, "options": options})

    votes = [
        {"speaker": COUNCIL_ROSTER[seat], "model": model, "vote": None, "status": "abstained", "error": error}
        if (error := abstention_errors.get(seat))
        else {"speaker": COUNCIL_ROSTER[seat], "model": model, "vote": ballots[seat], "status": "cast"}
        for seat, model in enumerate(models)
    ]
    tally = {
        "total_ballots": 3,
        "cast_ballots": 2,
        "abstentions": 1,
        "options": [{"option": option, "votes": count} for option, count in zip(options, counts, strict=True)],
        "winners": winners,
        "tie": len(winners) > 1,
    }
    stored_ballot_type = ballot_type or "single_choice"
    (artifact,) = await council.artifacts()
    assert (artifact.artifact_type, artifact.state["stream_status"]) == ("model_council", "complete")
    content = artifact.content
    assert {key: content[key] for key in ("judgment_type", "ballot_type", "options", "votes", "tally", "answer")} == {
        "judgment_type": ["vote"],
        "ballot_type": stored_ballot_type,
        "options": options,
        "votes": votes,
        "tally": tally,
        "answer": answer,
    }
    assert (content["phase"], content["synthesis"], content["degraded"]) == ("complete", None, False)
    assert len(content["turns"]) == 3
    assert all(f"BALLOT TYPE: {stored_ballot_type}" in message for message in council.member_messages)
    result = _result(events)
    assert {key: result[key] for key in ("type", "answer", "ballot_type", "options", "votes", "tally")} == {
        "type": "model_council_result",
        "answer": answer,
        "ballot_type": stored_ballot_type,
        "options": options,
        "votes": votes,
        "tally": tally,
    }
    casting, *ballot_requests = council.llm.requests
    assert (casting["call"], casting["model"]) == ("casting", council.available[0])
    assert sorted(ballot_requests, key=lambda request: models.index(request["model"])) == [
        {"call": "vote", "model": model, "reasoning": background_reasoning_for_model(model)} for model in models
    ]


async def test_a_vote_no_member_can_cast_fails_the_call_without_naming_a_winner(council: _Council) -> None:
    """Fails when a vote in which every ballot failed reports a winner or completes the artifact."""
    models = council.available[:2]
    council.llm.ballots = dict.fromkeys(models, RuntimeError("ballot provider outage"))

    events = await council.run(
        {"question": "Q", "models": models, "rounds": 1, "judgment_type": ["vote"], "options": ["Ship", "Wait"]}
    )

    result = _result(events)
    assert (result["type"], result["error"]) == (
        "model_council_partial",
        "Model Council voting failed: no member cast a valid vote.",
    )
    (artifact,) = await council.artifacts()
    assert artifact.state["stream_status"] == "error"
    assert artifact.content["tally"]["winners"] == []
    assert "answer" not in artifact.content


@pytest.mark.parametrize(
    ("arguments", "error_type", "message"),
    [
        (
            {"judgment_type": ["vote"]},
            "INVALID_BALLOT_OPTIONS",
            "options is required when judgment_type is ['vote']: pass the exact option strings the council votes on.",
        ),
        (
            {"options": ["Ship", "Wait"]},
            "INVALID_BALLOT_OPTIONS",
            "options is only valid when judgment_type is ['vote']; omit it.",
        ),
        (
            {"judgment_type": ["rapporteur"], "ballot_type": "multi_choice"},
            "INVALID_BALLOT_TYPE",
            "ballot_type is only valid when judgment_type is ['vote']; omit it.",
        ),
        (
            {"judgment_type": ["vote", "majority_opinion"], "options": ["Ship", "Wait"]},
            "INVALID_JUDGMENT_TYPE",
            "judgment_type 'vote' must be used alone; it cannot be combined with other sections.",
        ),
        (
            {"judgment_type": ["vote"], "options": ["Ship"]},
            "INVALID_BALLOT_OPTIONS",
            "options must contain between 2 and 8 values.",
        ),
        (
            {"judgment_type": ["vote"], "options": ["Ship", "Ship"]},
            "INVALID_BALLOT_OPTIONS",
            "options cannot contain duplicate values.",
        ),
    ],
)
async def test_vote_arguments_are_refused_outside_their_contract_before_anything_runs(
    council: _Council, arguments: dict[str, Any], error_type: str, message: str
) -> None:
    """Fails when a vote without valid options, or options or ballot_type on a judgment that is not a vote, is
    accepted, reaches an LLM, or leaves an artifact behind."""
    refused = _terminal(
        await council.run({"question": "Q", "models": council.available[:2], **arguments}), EventType.ERROR
    )

    assert (refused.content["error_type"], refused.content["error_message"]) == (error_type, message)
    assert council.llm.requests == []
    assert await council.artifacts() == []


def _llm_config_client(tenant: str) -> httpx.AsyncClient:
    """The LLM config endpoints as a tenant admin of ``tenant``."""
    from agentflow_core.app.endpoints import llm as llm_endpoint
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    app = FastAPI()

    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(llm_endpoint.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|council-admin"),
        email="admin@example.com",
        tenant_name=tenant,
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )
    app.dependency_overrides[llm_endpoint.get_current_principal] = lambda: principal
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def test_admin_reads_the_seeded_default_and_replaces_it_with_enabled_models_only(council: _Council) -> None:
    """Fails when the config API does not return the seeded list, accepts duplicates or a model the tenant cannot
    run, or does not return and persist the list it accepted."""
    chosen = council.available[:3]
    async with _llm_config_client(council.tenant) as client:
        read = await client.get("/api/v1/llm/config")
        assert read.status_code == 200, read.text
        assert read.json()["default_council_models"] == _SEEDED_DEFAULT

        duplicated = await client.put(
            "/api/v1/llm/config/council-default", json={"default_council_models": [chosen[0], chosen[0]]}
        )
        assert duplicated.status_code == 422
        unavailable = await client.put(
            "/api/v1/llm/config/council-default", json={"default_council_models": [chosen[0], "xai/grok-4"]}
        )
        assert (unavailable.status_code, unavailable.json()["detail"]) == (
            422,
            "Models not available in this tenant: 'xai/grok-4'.",
        )

        saved = await client.put("/api/v1/llm/config/council-default", json={"default_council_models": chosen})
        assert saved.status_code == 200, saved.text
        assert saved.json()["default_council_models"] == chosen
        reread = await client.get("/api/v1/llm/config")
    assert reread.json()["default_council_models"] == chosen


async def test_disabling_a_default_council_model_is_refused_like_an_agent_selected_model(council: _Council) -> None:
    """Fails when model availability can be updated to disable a model the workspace default council models list,
    when the refusal is not the agent-reference conflict (409 ``model_access_referenced``, same shape) naming
    default_council_models and the model, or when the refused update is saved anyway."""
    workspace_default = council.available[:3]
    async with _llm_config_client(council.tenant) as client:
        saved = await client.put(
            "/api/v1/llm/config/council-default", json={"default_council_models": workspace_default}
        )
        assert saved.status_code == 200, saved.text
        enabled = saved.json()["enabled_models"]
        removed = workspace_default[1]

        refused = await client.put(
            "/api/v1/llm/config/availability",
            json={"disabled_providers": [], "enabled_models": [model for model in enabled if model != removed]},
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == {
            "code": "model_access_referenced",
            "message": (
                "Cannot remove model access listed in the workspace default council models "
                f"(default_council_models): {removed}. Replace these models in the default council models first."
            ),
            "agent_ids": [],
            "agents": [],
            "model_ids": [removed],
        }
        reread = await client.get("/api/v1/llm/config")
    assert reread.json()["enabled_models"] == enabled
    assert reread.json()["default_council_models"] == workspace_default


async def _dispatch(
    council: _Council, arguments: dict[str, Any]
) -> tuple[dict[str, Any], list[Any], list[str], list[str]]:
    """Run one ``model_council`` call through MainAgent's tool executor on a verbose stream.

    Returns the input on the call's live START event, the conversation's saved tool requests, the argument names
    the agent's model is offered for the tool, and the call's error messages.
    """
    from agentflow_core.agents.agent_factory import AgentFactory
    from agentflow_core.agents.tool_executor import ToolExecutor
    from agentflow_core.models.executable import ExecutionContext, reserve_owned_seq_block

    db = await get_database()
    message_id = RealTestDataFactory.create_unique_id("msg")
    await ConversationPartStore(db).create_conversation_part(
        ConversationPartData(
            id=RealTestDataFactory.create_unique_id("user"),
            conversation_id=council.conversation_id,
            part_type="user",
            seq=await conversation_part_store.reserve_conversation_part_seq_block(council.conversation_id, 1),
            content="Convene the council",
            started_at=utc_now_aware(),
        )
    )
    call_id = RealTestDataFactory.create_unique_id("call")
    live_inputs: list[Any] = []
    errors: list[str] = []
    async with _canvas_writer(council.tenant, (council.conversation_id, message_id)) as (root_call_id, agent_id):
        agent = await AgentFactory.create_from_db(agent_id)
        (offered,) = [
            definition["function"]["parameters"]
            for definition in agent.tool_manager.get_openai_tools()
            if definition["function"]["name"] == "model_council"
        ]
        initial_seq, seq_block_end = await reserve_owned_seq_block(council.conversation_id)
        context = ExecutionContext(
            call_id=root_call_id,
            root_call_id=root_call_id,
            conversation_id=council.conversation_id,
            message_id=message_id,
            user_id=_OWNER,
            stream=False,
            verbose=True,
            initial_seq=initial_seq,
            seq_block_end=seq_block_end,
        )
        executor = ToolExecutor(
            tool_manager=agent.tool_manager,
            memory_manager=agent.memory_manager,
            agent_name=agent.name,
            agent_id=agent._db_agent_id,
            expected_tool_fingerprints=agent._active_tool_policy_fingerprints,
        )
        call = {
            "id": call_id,
            "type": "function",
            "function": {"name": "model_council", "arguments": json.dumps(arguments)},
        }
        async for event in executor.execute(tool_calls=[call], context=context):
            if event.type == EventType.START and event.call_id == call_id:
                live_inputs.append(json.loads(event.content["input"]))
            if event.type == EventType.ERROR and event.call_id == call_id:
                errors.append(event.content["error_message"])
        await drain_background_tasks(timeout=30)
    async with tenant_context(council.tenant):
        parts = await ConversationService.get_conversation_parts(council.conversation_id, limit=None)
    (live_input,) = live_inputs
    requests = [part for part in parts if part.part_type == "tool_request"]
    return live_input, requests, sorted(offered["properties"]), errors


async def test_blank_models_seat_the_workspace_default_and_the_input_records_them(council: _Council) -> None:
    """Fails when a call without models seats anything but the whole workspace default list (no council_size) or
    its first council_size models, when a council_size past the list is not refused, when the call's input does
    not show the seated models, or when the saved call gains a value the agent did not send."""
    workspace_default = council.available[:4]
    async with tenant_context(council.tenant):
        await get_tenant_llm_service().set_default_council_models(council.tenant, workspace_default, updated_by="admin")

        whole_input, (whole,), offered, whole_errors = await _dispatch(council, {"question": "Q", "rounds": 1})
        sized_input, (_whole, sized), _offered, sized_errors = await _dispatch(
            council, {"question": "Q", "council_size": 2, "rounds": 1}
        )
        _input, _requests, _offered, too_many = await _dispatch(
            council, {"question": "Q", "council_size": 5, "rounds": 1}
        )

    assert "models" in offered
    assert (whole_errors, sized_errors) == ([], [])
    assert council.member_models == workspace_default + workspace_default[:2]
    assert whole_input == {"question": "Q", "rounds": 1, "models": workspace_default}
    assert whole.input_data == {"question": "Q", "rounds": 1}
    assert whole.extra_metadata["filled_arguments"] == {"models": workspace_default}
    assert sized_input == {"question": "Q", "council_size": 2, "rounds": 1, "models": workspace_default[:2]}
    assert sized.input_data == {"question": "Q", "council_size": 2, "rounds": 1}
    assert sized.extra_metadata["filled_arguments"] == {"models": workspace_default[:2]}
    assert too_many == [
        f"council_size 5 needs 5 models, but the workspace's default council models list 4: "
        f"{', '.join(workspace_default)}. Pass models, or lower council_size."
    ]


async def test_locked_models_are_hidden_refused_when_supplied_and_seated(council: _Council) -> None:
    """Fails when a workspace-locked models value is offered to the agent's model, accepted from the agent, or not
    the models the members run on and the call's input shows."""
    from agentflow_core.tools.tool_service import ToolService

    locked = council.available[1:4]
    async with tenant_context(council.tenant):
        tool = await ToolService.get_tool_by_name("model_council")
        assert tool is not None
        async with (await get_database()).async_session_factory() as session:
            assert await ToolService.set_tool_argument_settings(
                tool.id, locked_arguments={"models": locked}, bound_arguments={}, session=session
            )
            await session.commit()

        supplied_input, _requests, offered, refused = await _dispatch(
            council, {"question": "Q", "models": council.available[:2], "rounds": 1}
        )
        assert "models" not in offered
        assert refused == [
            "Tool 'model_council' does not accept 'models': a workspace admin fixed this argument. Call the tool "
            "again without it."
        ]
        assert council.member_models == []
        assert council.llm.requests == []

        live_input, (_refused, requested), _offered, errors = await _dispatch(council, {"question": "Q", "rounds": 1})

    assert supplied_input == {"question": "Q", "models": council.available[:2], "rounds": 1}
    assert errors == []
    assert council.member_models == locked
    assert live_input == {"question": "Q", "rounds": 1, "models": locked}
    assert requested.input_data == {"question": "Q", "rounds": 1}
    assert requested.extra_metadata["filled_arguments"] == {"models": locked}


async def test_a_blank_call_is_refused_when_the_workspace_list_holds_fewer_than_two_models(council: _Council) -> None:
    """Fails when a call without models or council_size runs a council on a default list of fewer than two models,
    pads it with another model, or is refused without telling the agent the list is short."""
    async with tenant_context(council.tenant), (await get_database()).async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE tenant_config SET default_council_models = CAST(:models AS jsonb)"),
            {"models": json.dumps([council.available[0]])},
        )
        await session.commit()

    refused = _terminal(await council.run({"question": "Q", "rounds": 1}), EventType.ERROR)

    assert (refused.content["error_type"], refused.content["error_message"]) == (
        "VALIDATION_ERROR",
        "The workspace default council list has 1 models; a council needs at least 2. A workspace admin must set "
        "default council models.",
    )
    assert council.llm.requests == []
    assert council.member_models == []
    assert await council.artifacts() == []


async def test_a_locked_model_must_be_enabled_and_one_disabled_later_is_reported_to_the_admin(
    council: _Council,
) -> None:
    """Fails when a models lock naming a model the workspace has not enabled is saved, or when a locked model that
    is disabled afterwards runs, is replaced, or is refused with the agent-facing message instead of the admin's."""
    from agentflow_core.tools.tool_service import ToolService

    later_disabled = next(model for model in reversed(council.available) if model not in _SEEDED_DEFAULT)
    locked = [council.available[0], later_disabled]
    async with tenant_context(council.tenant):
        tool = await ToolService.get_tool_by_name("model_council")
        assert tool is not None
        async with (await get_database()).async_session_factory() as session:
            with pytest.raises(ValueError, match="model 'xai/grok-4' is not enabled in this workspace"):
                await ToolService.set_tool_argument_settings(
                    tool.id,
                    locked_arguments={"models": [council.available[0], "xai/grok-4"]},
                    bound_arguments={},
                    session=session,
                )
        async with (await get_database()).async_session_factory() as session:
            assert await ToolService.set_tool_argument_settings(
                tool.id, locked_arguments={"models": locked}, bound_arguments={}, session=session
            )
            await session.commit()
        policy = await get_tenant_llm_service().get_model_policy(council.tenant)
        await get_tenant_llm_service().set_model_availability(
            council.tenant,
            disabled_providers=[],
            enabled_models=sorted(model for model in policy.enabled_models if model != later_disabled),
            updated_by="admin",
        )

        _input, _requests, _offered, refused = await _dispatch(council, {"question": "Q", "rounds": 1})

    (message,) = refused
    assert message.startswith(
        f"The models '{later_disabled}' a workspace admin fixed for tool 'model_council' is unavailable and cannot "
        "sit on the Model Council: "
    )
    assert message.endswith("A workspace admin needs to update this tool's lock on 'models'.")
    assert council.member_models == []
    assert council.llm.requests == []


async def test_optional_council_cold_profile_preserves_history_identity_and_user_grant(council: _Council):
    """Disabling code must neither rewrite real artifacts nor replace the hidden system agent."""
    import hashlib
    import os
    from pathlib import Path

    from agentflow_core.tenant_discovery import build_tenant_database_url

    await council.run({"question": "Keep the accepted history?", "models": council.available[:2], "rounds": 1})
    (artifact,) = await council.artifacts()
    digest = hashlib.sha256(json.dumps(artifact.content, sort_keys=True).encode()).hexdigest()
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE agent_tools SET assignment_source='user', archived_at = NULL WHERE agent_id=(SELECT id "
                "FROM agents WHERE name='MainAgent') AND tool_id=(SELECT id FROM tools WHERE name='model_council')"
            )
        )
    environment = {
        **os.environ,
        "DATABASE_URL": build_tenant_database_url(council.tenant),
        "AGENTFLOW_EXTENSION_MODULES": "",
        "AGENTFLOW_DEFAULT_CONTENT_ENABLED": "true",
        "AGENTFLOW_AGENT_PACKAGES": "agentflow_core.bundled.agents",
        "AGENTFLOW_TOOL_PACKAGES": "agentflow_core.bundled.tools",
        "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED": "false",
    }
    for enabled in (False, True):
        environment["AGENTFLOW_FIRST_PARTY_MODULES"] = (
            "agentflow_core.first_party.brand,agentflow_core.first_party.model_council"
            if enabled
            else "agentflow_core.first_party.brand"
        )
        process = await create_fast_child(
            "-m",
            "tests.fixtures.council_profile_probe",
            council.tenant,
            artifact.id,
            digest,
            "enabled" if enabled else "disabled",
            warm=False,
            reports_ready=True,
            cold=not enabled,
            cwd=Path(__file__).resolve().parents[3],
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 50)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode == 0, output.decode()
