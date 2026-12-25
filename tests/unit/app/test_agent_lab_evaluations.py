"""Eval settings must survive recommendation comparison, and promotion needs matching validation."""

from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException, Request
from pydantic import ValidationError
import pytest

from agentflow_core.agent_lab.conversations import AGENT_LAB_METADATA_KEY
from agentflow_core.app import agent_lab_promotion as promotion, agent_lab_sessions, agent_lab_winner
from agentflow_core.app.endpoints import agent_lab_evaluations as improvements
from agentflow_core.app.endpoints.eval_run_again import run_again_configurations
from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides
from agentflow_core.catalog.evaluation_config_integrity import EvaluationConfigurationConflict
from agentflow_core.database.base import AGENT_LAB_ORIGIN_TYPE, ConversationData
from agentflow_core.evals.evaluation_lab import EvaluationLabRunReference, EvaluationLabSource
from agentflow_core.evals.judge_contract import capture_judge_contract
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.model_requests.parameters import LLMRequestParameters
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides
from tests.fixtures.agent_lab_session_store import serve_agent_lab_sessions


def source() -> EvaluationLabSource:
    return EvaluationLabSource(
        run_id="eval-original",
        attempt_id="attempt-original",
        question_id="question-original",
        turns=[
            {
                "turn_id": "original-turn",
                "question": "Find the source",
                "expected_answer": "Use the source",
                "required_tool_calls": ["retrieval"],
                "forbidden_tool_calls": ["send_email"],
            }
        ],
        eval_environment="demo",
        tool_mocks=[
            {"tool_id": "read-tool", "tool_name": "retrieval", "contract_hash": "a" * 64, "response": {"sources": []}}
        ],
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning=ReasoningConfig(mode="effort", effort="medium"),
        judge_max_tokens=4096,
        judge_contract=capture_judge_contract(instructions="Fixture rubric", role="Fixture judge", response_format={}),
        runtime_overrides={
            "model": "openai/gpt-5.4-mini",
            "reasoning": {"mode": "effort", "effort": "low"},
            "max_tokens": 4096,
            "temperature": 1.0,
        },
        verdict={"verdict": "fail", "reason": "Missing source"},
        source_config_fingerprint="a" * 64,
    )


@pytest.mark.parametrize("snapshot_tokens", [4096, "invalid-historical-value"])
async def test_improve_in_lab_preserves_the_visible_prompt_and_answer(monkeypatch, snapshot_tokens):
    from agentflow_core.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    snapshot = source()
    attempt = SimpleNamespace(
        id=snapshot.attempt_id,
        status="completed",
        conversation_id="candidate-conversation",
        model_id=snapshot.runtime_overrides["model"],
        reasoning=ReasoningConfig.model_validate(snapshot.runtime_overrides["reasoning"]),
        agent_id="source-agent",
        request_overrides={},
        judge_attempts=[
            SimpleNamespace(
                attempt_number=1,
                conversation_id="judge-conversation",
                model_id=snapshot.judge_model_id,
                reasoning=snapshot.judge_reasoning,
                verdict=snapshot.verdict,
                judge_contract=snapshot.judge_contract.model_dump(mode="json"),
            )
        ],
    )
    question = SimpleNamespace(
        id=snapshot.question_id,
        turns=snapshot.turns,
        scenario_id=None,
        eval_environment=snapshot.eval_environment,
        tool_mocks=snapshot.tool_mocks,
        tool_effects_mode=snapshot.tool_effects_mode,
        candidate_attempts=[attempt],
    )
    parts = [
        ConversationPartData(
            id="visible-prompt",
            conversation_id=attempt.conversation_id,
            part_type="user",
            seq=1,
            content="Find the source",
        ),
        ConversationPartData(
            id="internal-prompt",
            conversation_id=attempt.conversation_id,
            part_type="user",
            seq=2,
            content="Internal follow-up",
            extra_metadata={"ui_hidden": True},
        ),
        ConversationPartData(
            id="delegated-prompt",
            conversation_id=attempt.conversation_id,
            part_type="user",
            seq=3,
            content="Delegated work",
            parent_call_id="child-call",
        ),
        ConversationPartData(
            id="original-answer",
            conversation_id=attempt.conversation_id,
            part_type=AGENT_TEXT_PART_TYPE,
            seq=4,
            content="The original response",
            status="completed",
        ),
    ]
    monkeypatch.setattr(
        improvements.evals,
        "require_tenant_evaluation_run",
        AsyncMock(return_value=SimpleNamespace(id=snapshot.run_id, questions=[question], agent_configuration=None)),
    )
    monkeypatch.setattr(improvements.ConversationService, "get_conversation_parts", AsyncMock(return_value=parts))
    recorded_models = {attempt.conversation_id: attempt.model_id, "judge-conversation": snapshot.judge_model_id}

    async def get_parameters(conversation_id, call_id=None):
        # A historical (pre-receipt) value is only retained in the request trace.
        if isinstance(snapshot_tokens, str):
            return []
        return [LLMRequestParameters(model_id=recorded_models[conversation_id], max_tokens=snapshot_tokens)]

    async def get_conversation_trace(conversation_id, call_ids=None):
        params = {"model": recorded_models[conversation_id], "max_tokens": snapshot_tokens}
        return {"calls": [{"usage": {"success": True}, "request_snapshot_metadata": {"params": params}}]}

    monkeypatch.setattr(improvements, "get_parameters", get_parameters)
    monkeypatch.setattr(improvements, "get_conversation_trace", get_conversation_trace)
    monkeypatch.setattr(improvements, "configuration_fingerprint", AsyncMock(return_value="a" * 64))
    session = SimpleNamespace(id="lab-session")
    create = AsyncMock(return_value=session)
    monkeypatch.setattr(improvements.lab, "start_agent_lab_session", create)

    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("lab-owner"), tenant_name="lab-tenant", token_scopes=("agentflow:admin",)
    )
    if isinstance(snapshot_tokens, str):
        with pytest.raises(HTTPException) as invalid:
            await improvements.improve_evaluation_in_lab(snapshot.run_id, attempt.id, principal)
        assert invalid.value.status_code == 409
        assert invalid.value.detail == "The retained parameters no longer meet the current contract; run a new baseline"
        create.assert_not_called()
        return
    result = await improvements.improve_evaluation_in_lab(snapshot.run_id, attempt.id, principal)

    assert result.id == "lab-session"
    passed_source = create.await_args.kwargs["evaluation_source"]
    assert passed_source.runtime_overrides == {
        "model": snapshot.runtime_overrides["model"],
        "reasoning": snapshot.runtime_overrides["reasoning"],
        "max_tokens": 4096,
    }
    assert passed_source.run_id == snapshot.run_id
    assert passed_source.judge_contract == snapshot.judge_contract
    assert (
        json.loads(passed_source.model_dump_json())["runtime_overrides"]["reasoning"]
        == snapshot.runtime_overrides["reasoning"]
    )
    seed = create.await_args.kwargs["request"].seed
    assert seed.source_conversation_id == attempt.conversation_id
    assert seed.source_user_part_id == "visible-prompt"
    assert seed.source_assistant_part_id == "original-answer"


def response() -> SimpleNamespace:
    return SimpleNamespace(
        runtime_overrides=AgentRuntimeOverrides(reasoning=ReasoningConfig(mode="effort", effort="medium")),
        effective_config=CandidateConfigOverrides(selected_tools=[], skills=[], artifacts=[]),
        setup=None,
    )


def test_proposed_execution_preserves_original_limits_and_explicit_empty_selections() -> None:
    model, reasoning, overrides = improvements._execution_config(source(), response())
    assert model == "openai/gpt-5.4-mini"
    assert reasoning == ReasoningConfig(mode="effort", effort="medium")
    assert overrides == {"max_tokens": 4096, "temperature": 1.0, "selected_tools": [], "skills": [], "artifacts": []}


@pytest.mark.parametrize("origin", ["runtime", "request"])
def test_comparison_model_switch_omits_inherited_sampling_from_both_sources(origin):
    snapshot = source()
    sampling = {"temperature": 0.6, "top_p": 0.8, "frequency_penalty": 0.2, "presence_penalty": 0.3}
    snapshot.runtime_overrides["model"] = "xai/grok-4.7"
    if origin == "runtime":
        snapshot.runtime_overrides.update(sampling)
    else:
        snapshot.request_overrides.update(sampling)
    proposed = response()
    proposed.runtime_overrides = AgentRuntimeOverrides(
        model="openai/gpt-6.1-sol", reasoning=ReasoningConfig(mode="effort", effort="medium")
    )
    model, reasoning, overrides = improvements._execution_config(snapshot, proposed)
    assert model == "openai/gpt-6.1-sol"
    assert reasoning == ReasoningConfig(mode="effort", effort="medium")
    assert overrides == {"max_tokens": 4096, "selected_tools": [], "skills": [], "artifacts": []}
    inherited = snapshot.runtime_overrides if origin == "runtime" else snapshot.request_overrides
    assert {key: inherited[key] for key in sampling} == sampling


def test_improving_a_tested_draft_preserves_its_original_resource_and_prompt_overrides():
    snapshot = source().model_copy(
        update={
            "request_overrides": {
                "selected_tools": ["read"],
                "skills": ["source-skill"],
                "prompt_blocks": [{"name": "original_draft", "body": "Read all sources"}],
            }
        }
    )
    proposed = response()
    proposed.effective_config = CandidateConfigOverrides(
        prompt_blocks=[{"name": "verification", "body": "Check facts"}]
    )
    _, _, overrides = improvements._execution_config(snapshot, proposed)
    assert overrides["selected_tools"] == ["read"]
    assert overrides["skills"] == ["source-skill"]
    assert [block["name"] for block in overrides["prompt_blocks"]] == ["original_draft", "verification"]


async def test_recommendation_reasoning_replaces_original_reasoning_intent() -> None:
    proposed = response()
    proposed.runtime_overrides = AgentRuntimeOverrides(reasoning=ReasoningConfig(mode="effort", effort="high"))
    _, reasoning, overrides = improvements._execution_config(source(), proposed)
    assert reasoning == ReasoningConfig(mode="effort", effort="high")
    assert "reasoning" not in overrides


@pytest.mark.parametrize(
    "payload",
    [
        {"candidate_ids": ["same", "same"], "scope": "attempt", "max_cost_usd": "1.00"},
        {"candidate_ids": [str(i) for i in range(6)], "scope": "question_set", "max_cost_usd": "1.00"},
        {
            "candidate_ids": ["one", "two"],
            "scope": "question_set",
            "validation_question_set_ids": ["fresh"],
            "max_cost_usd": "1.00",
        },
        {
            "candidate_ids": ["one"],
            "scope": "attempt",
            "validation_question_set_ids": ["fresh"],
            "max_cost_usd": "1.00",
        },
        {"candidate_ids": ["one"], "scope": "question_set", "evaluation_run_id": "sweep", "max_cost_usd": "1.00"},
        {"candidate_ids": ["one"], "scope": "attempt", "max_cost_usd": "0.00"},
        {"candidate_ids": ["one"], "scope": "attempt", "max_cost_usd": 1},
    ],
)
def test_invalid_comparison_is_refused_before_dispatch(payload) -> None:
    with pytest.raises(ValidationError):
        improvements.LabEvaluationRequest.model_validate(payload)


@pytest.mark.parametrize(
    "state",
    [
        "no_validation",
        "running",
        "changed_config",
        "unjudged",
        "partial_set",
        "changed_judge",
        "changed_mocks",
        "wrong_session",
        "wrong_draft",
        "stale_fingerprint",
        "selected_sweep",
        "fresh_validation",
        "fresh_selected_sweep",
        "overlapping_question",
        "baseline_missing",
        "baseline_unjudged",
        "baseline_changed",
        "both_fail",
        "tie",
        "regressed",
        "per_call_settings",
        "reasoning_summary",
        "complete",
    ],
)
async def test_promotion_requires_completed_unchanged_fully_judged_question_set(monkeypatch, state) -> None:
    snapshot, proposed = source(), response()
    if state == "per_call_settings":
        snapshot.request_overrides = {"image_detail": "low"}
    if state == "reasoning_summary":
        proposed.runtime_overrides.reasoning_summary = "detailed"
    _, reasoning, overrides = improvements._execution_config(snapshot, proposed)
    candidate = SimpleNamespace(
        attempt_number=1,
        candidate_position=0,
        status="completed",
        model_id="openai/gpt-5.4-mini",
        reasoning=reasoning.model_dump(mode="json"),
        request_overrides=overrides,
        judge_attempts=[SimpleNamespace(attempt_number=1, status="completed", verdict={"verdict": "pass"})],
    )
    run = SimpleNamespace(
        status="running" if state == "running" else "completed",
        questions=[
            SimpleNamespace(
                candidate_attempts=[candidate],
                turns=snapshot.model_dump(mode="json")["turns"],
                scenario_id=None,
                eval_environment="demo",
                tool_mocks=snapshot.tool_mocks,
            )
        ],
        judge_model_id=snapshot.judge_model_id,
        judge_reasoning=snapshot.judge_reasoning.model_dump(mode="json"),
        judge_request_overrides={"max_tokens": 4096},
        source_evaluation={
            "run_id": snapshot.run_id,
            "attempt_id": snapshot.attempt_id,
            "session_id": "lab-session",
            "scope": "question_set",
            "candidate_ids": ["proposal-1"],
            "source_config_fingerprint": "a" * 64,
        },
    )
    if state == "changed_config":
        candidate.request_overrides = {**overrides, "max_tokens": 16384}
    if state == "unjudged":
        candidate.judge_attempts[0].verdict = None
    if state == "wrong_session":
        run.source_evaluation["session_id"] = "another-lab"
    if state == "wrong_draft":
        run.source_evaluation["candidate_ids"] = ["different-draft"]
    if state == "stale_fingerprint":
        run.source_evaluation["source_config_fingerprint"] = "b" * 64
    if state in {"selected_sweep", "fresh_selected_sweep"}:
        candidate.model_id = "openai/gpt-5.4"
        candidate.reasoning = {"mode": "effort", "effort": "high"}
        candidate.candidate_position = 1
        run.source_evaluation["candidate_ids"] = ["proposal-1", "proposal-1"]
        # Another model's provider failure must not block the fully judged selected model.
        run.questions[0].candidate_attempts.append(
            SimpleNamespace(candidate_position=0, attempt_number=1, status="failed")
        )
    monkeypatch.setattr(
        agent_lab_sessions, "agent_lab_payload", lambda _: {"evaluation_source": snapshot.model_dump(mode="json")}
    )
    monkeypatch.setattr(
        agent_lab_sessions, "stored_candidates", lambda _: [SimpleNamespace(id="proposal-1", agent_id="source-agent")]
    )
    monkeypatch.setattr(improvements, "require_configuration_fingerprint", AsyncMock())
    monkeypatch.setattr(agent_lab_sessions, "require_configuration_fingerprint", AsyncMock())
    monkeypatch.setattr(
        improvements.EvaluationRunService,
        "list_lab_evaluations",
        AsyncMock(
            return_value=[]
            if state == "no_validation"
            else [
                EvaluationLabRunReference(
                    run_id="eval-validation",
                    status="completed",
                    scope="question_set",
                    candidate_ids=["proposal-1"],
                    validation_question_set_ids=["reserved-set"],
                )
            ]
        ),
    )
    original = SimpleNamespace(questions=list(run.questions))
    if state in {
        "fresh_validation",
        "fresh_selected_sweep",
        "reasoning_summary",
        "overlapping_question",
        "baseline_missing",
        "baseline_unjudged",
        "baseline_changed",
        "both_fail",
        "tie",
        "regressed",
    }:
        original.question_set_ids = ["working-set"]
        run.question_set_ids = ["reserved-set"]
        run.source_evaluation["validation_question_set_ids"] = ["reserved-set"]
        original.questions = [
            SimpleNamespace(**{**vars(run.questions[0]), "turns": [{"question": "Earlier question"}]})
        ]
    if state == "overlapping_question":
        original.questions = list(run.questions)
    if state == "partial_set":
        original.questions = original.questions * 2
    if state == "changed_mocks":
        original.questions = [SimpleNamespace(**{**vars(run.questions[0]), "tool_mocks": []})]
    if state == "changed_judge":
        run.judge_request_overrides = {"max_tokens": 2048}

    baseline_model, baseline_reasoning, baseline_overrides = improvements._execution_config(
        snapshot, improvements.lab.AgentLabStoredMessageResponse(candidate_id="baseline", message_id="baseline")
    )
    baseline = SimpleNamespace(
        candidate_position=len(run.source_evaluation["candidate_ids"]),
        attempt_number=1,
        status="completed",
        model_id=baseline_model,
        reasoning=baseline_reasoning.model_dump(mode="json"),
        request_overrides=baseline_overrides,
        judge_attempts=[SimpleNamespace(attempt_number=1, status="completed", verdict={"verdict": "fail"})],
    )
    for attempt in (candidate, baseline):
        for judge in attempt.judge_attempts:
            judge.model_id = snapshot.judge_model_id
            judge.reasoning = snapshot.judge_reasoning.model_dump(mode="json")
            judge.judge_contract = snapshot.judge_contract.model_dump(mode="json")
    if state != "baseline_missing":
        run.source_evaluation["baseline_candidate_position"] = baseline.candidate_position
        run.questions[0].candidate_attempts.append(baseline)
    if state == "baseline_unjudged":
        baseline.judge_attempts = []
    if state == "baseline_changed":
        baseline.request_overrides = {**baseline.request_overrides, "max_tokens": 123}
    if state in {"both_fail", "regressed"}:
        candidate.judge_attempts[0].verdict = {"verdict": "fail"}
    if state in {"tie", "regressed"}:
        baseline.judge_attempts[0].verdict = {"verdict": "pass"}

    async def get_run(*, run_id):
        return original if run_id == snapshot.run_id else run

    monkeypatch.setattr(improvements.EvaluationRunService, "get_run", get_run)
    if state in {"fresh_validation", "fresh_selected_sweep"}:
        validated = await agent_lab_winner.require_evaluated_lab_winner(
            SimpleNamespace(id="lab-session", owner_user_id="owner"),
            "proposal-1",
            proposed,
            **(
                {"evaluation_run_id": "eval-validation", "candidate_position": 1}
                if state == "fresh_selected_sweep"
                else {}
            ),
        )
        assert validated.runtime.max_tokens == 4096
        assert validated.runtime.reasoning == (
            ReasoningConfig(mode="effort", effort="high") if state == "fresh_selected_sweep" else reasoning
        )
        assert validated.runtime.model == (
            "openai/gpt-5.4" if state == "fresh_selected_sweep" else "openai/gpt-5.4-mini"
        )
    elif state == "reasoning_summary":
        # The winner is valid evidence; saving it as an agent refuses the per-call setting.
        validated = await agent_lab_winner.require_evaluated_lab_winner(
            SimpleNamespace(id="lab-session", owner_user_id="owner"), "proposal-1", proposed
        )
        with pytest.raises(HTTPException) as failure:
            promotion.require_persistable_agent_overrides(validated.overrides)
        assert failure.value.status_code == 409
        assert (
            failure.value.detail == "These per-call settings cannot be saved as agent configuration: reasoning_summary"
        )
    else:
        with pytest.raises(HTTPException) as failure:
            await agent_lab_winner.require_evaluated_lab_winner(
                SimpleNamespace(id="lab-session", owner_user_id="owner"), "proposal-1", proposed
            )
        assert failure.value.status_code == 409


async def test_legacy_snapshot_is_exact_and_missing_or_ambiguous_successful_calls_are_refused(monkeypatch) -> None:
    monkeypatch.setattr(improvements, "get_parameters", AsyncMock(return_value=[]))
    calls = [
        {
            "call_id": "root-call",
            "usage": {"success": True},
            "request_snapshot_metadata": {"params": {"max_tokens": 4096, "temperature": 0.0}},
        },
        {
            "call_id": "child-call",
            "usage": {"success": True},
            "request_snapshot_metadata": {"params": {"max_tokens": 16384, "temperature": 0.2}},
        },
    ]
    trace = AsyncMock(return_value={"calls": calls})
    monkeypatch.setattr(improvements, "get_conversation_trace", trace)
    assert await improvements._snapshot_parameters("conversation", "root-call") == {
        "max_tokens": 4096,
        "temperature": 0.0,
    }
    trace.assert_awaited_with("conversation", call_ids=["root-call"])
    with pytest.raises(HTTPException) as failure:
        await improvements._snapshot_parameters("conversation")
    assert failure.value.status_code == 409
    trace.assert_awaited_with("conversation", call_ids=None)
    calls.append({"call_id": "root-call", "usage": {"success": True}, "request_snapshot_metadata": None})
    with pytest.raises(HTTPException) as incomplete:
        await improvements._snapshot_parameters("conversation", "root-call")
    assert incomplete.value.status_code == 409


@pytest.mark.parametrize("selection", ["matching", "missing", "changed", "wrong_model"])
async def test_retained_parameters_require_the_exact_saved_schema_and_provider_model(monkeypatch, selection):
    from agentflow_core.model_requests.parameters import parameters_from_request

    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "answer",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": False,
            },
        },
    }
    receipt = parameters_from_request(
        {"model": "openai/gpt-5.4", "max_tokens": 1234, "response_format": response_format}
    )
    monkeypatch.setattr(improvements, "get_parameters", AsyncMock(return_value=[receipt]))
    monkeypatch.setattr(
        improvements, "get_conversation_trace", AsyncMock(side_effect=AssertionError("No diagnostic dependency"))
    )
    provided = (
        None if selection == "missing" else {"type": "json_object"} if selection == "changed" else response_format
    )
    expected_model = "openai/gpt-5.4-mini" if selection == "wrong_model" else "openai/gpt-5.4"
    if selection == "matching":
        assert await improvements._snapshot_parameters(
            "saved", recorded_response_format=provided, expected_model=expected_model
        ) == {
            "max_tokens": 1234,
            "response_format": response_format,
        }
    else:
        with pytest.raises(HTTPException) as failure:
            await improvements._snapshot_parameters(
                "saved", recorded_response_format=provided, expected_model=expected_model
            )
        assert failure.value.status_code == 409


@pytest.mark.parametrize(
    "scope,count,fresh,positions",
    [
        ("attempt", 1, False, [0]),
        ("question_set", 5, False, [0, 1, 2, 3, 4]),
        ("question_set", 5, False, [4, 1]),
        ("question_set", 1, True, [0]),
    ],
)
async def test_comparison_endpoint_queues_frozen_questions_and_exact_judge_and_proposal(
    monkeypatch, scope, count, fresh, positions
):
    monkeypatch.setattr("agentflow_core.app.candidate_config.AgentDefinitionStore", lambda db: db)
    from starlette.requests import Request

    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    snapshot = source()
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("lab-owner"), tenant_name="lab-tenant", token_scopes=("agentflow:admin",)
    )
    conversation = ConversationData(
        id="lab-session",
        owner_user_id=principal.user_id,
        title="Improve evaluation",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={AGENT_LAB_METADATA_KEY: {"candidates": []}},
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    proposed = response()
    proposed = improvements.lab.AgentLabMessageResponse(
        candidate_id="proposal-1",
        message_id="proposal-message",
        status="queued",
        content="",
        observed=False,
        runtime_overrides=proposed.runtime_overrides,
        effective_config=proposed.effective_config,
    )
    proposed.observed = False
    proposed.candidate_id = "proposal-1"
    candidate = SimpleNamespace(id="proposal-1", agent_id="agent-original", display_name="Broad search")
    candidates = [SimpleNamespace(**{**vars(candidate), "id": f"proposal-{i + 1}"}) for i in range(count)]
    selected = [candidates[i] for i in positions]
    proposals = [proposed.model_copy(update={"candidate_id": c.id}) for c in candidates]
    original_questions = [
        SimpleNamespace(
            id=snapshot.question_id,
            turns=snapshot.turns,
            scenario_id="scenario-a",
            eval_environment="demo",
            tool_mocks=snapshot.tool_mocks,
            tool_effects_mode=snapshot.tool_effects_mode,
        ),
        SimpleNamespace(
            id="second-question",
            turns=snapshot.turns,
            scenario_id="scenario-b",
            eval_environment="demo",
            tool_mocks=[],
            tool_effects_mode=snapshot.tool_effects_mode,
        ),
    ]
    original = SimpleNamespace(
        question_set_ids=["deleted-set"], questions=original_questions, source_evaluation=None, agent_configuration=None
    )
    require_access = serve_agent_lab_sessions(monkeypatch, conversation)
    monkeypatch.setattr(agent_lab_sessions, "require_writable_agent_lab_session", AsyncMock())
    monkeypatch.setattr(
        agent_lab_sessions,
        "agent_lab_payload",
        lambda _: {
            "evaluation_source": snapshot.model_dump(mode="json"),
            "source_seed": {"source_agent_id": candidate.agent_id},
        },
    )
    monkeypatch.setattr(agent_lab_sessions, "stored_candidates", lambda _: candidates)
    monkeypatch.setattr(improvements, "require_configuration_fingerprint", AsyncMock())
    monkeypatch.setattr(improvements, "load_configurable_agent_config", AsyncMock())
    monkeypatch.setattr(agent_lab_sessions, "require_configuration_fingerprint", AsyncMock())
    monkeypatch.setattr(
        improvements.lab,
        "agent_lab_auto_state",
        lambda _: SimpleNamespace(
            proposals=[
                SimpleNamespace(
                    approved_candidate_id="proposal-1", proposal=SimpleNamespace(title="Verify all sources")
                )
            ]
        ),
    )
    monkeypatch.setattr(improvements.ConversationService, "get_conversation_parts", AsyncMock(return_value=[object()]))
    monkeypatch.setattr(agent_lab_sessions, "stored_message_responses", lambda _: proposals)
    database = SimpleNamespace(
        get_agent=AsyncMock(return_value=AgentConfig(name="Source", llm_config=snapshot.runtime_overrides)),
        list_db_skills=AsyncMock(return_value=[]),
        list_db_artifacts=AsyncMock(return_value=[]),
        get_skills=AsyncMock(return_value=[]),
        get_artifacts=AsyncMock(return_value=[]),
    )
    assignments = AsyncMock(return_value={})
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.agent_lab_evidence.get_active_agent_tool_assignments", assignments
    )
    monkeypatch.setattr("agentflow_core.app.candidate_config.get_active_agent_tool_assignments", assignments)
    resource_ids = AsyncMock(return_value=(set(), set()))
    monkeypatch.setattr("agentflow_core.app.candidate_config.get_agent_lab_available_resource_ids", resource_ids)
    from agentflow_core.resource_catalog import RuntimeResourceCatalog

    monkeypatch.setattr(
        "agentflow_core.runtime_resources.composition.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.candidate_config.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.prompts.runtime_resource_catalog",
        AsyncMock(return_value=RuntimeResourceCatalog(skills=[], artifacts=[])),
    )
    monkeypatch.setattr(
        "agentflow_core.app.candidate_config.resolve_tenant_model",
        AsyncMock(
            return_value=SimpleNamespace(
                model=snapshot.runtime_overrides["model"], policy=SimpleNamespace(mode="platform")
            )
        ),
    )
    monkeypatch.setattr(improvements, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(improvements.evals, "require_tenant_evaluation_run", AsyncMock(return_value=original))
    judge_agent = SimpleNamespace(_db_agent_id="judge-agent", config=SimpleNamespace(llm_config={}))
    monkeypatch.setattr(
        improvements.evals,
        "get_agent_registry",
        lambda: SimpleNamespace(get_agent_by_name=AsyncMock(return_value=judge_agent)),
    )
    tenant_models = SimpleNamespace(get_model_policy=AsyncMock(return_value=None), resolve_model=AsyncMock())
    monkeypatch.setattr(improvements.evals, "get_tenant_llm_service", lambda: tenant_models)
    monkeypatch.setattr(improvements, "get_execution_principal", AsyncMock(return_value=principal))
    queued = AsyncMock(return_value="new-run")
    monkeypatch.setattr(improvements.EvaluationRunService, "create_run", queued)
    queued_run = SimpleNamespace(
        id="new-run",
        name="Lab comparison",
        agent_configuration=None,
        owner_user_id=principal.user_id,
        trials_per_question=1,
        source_evaluation=None,
        status="queued",
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        question_set_ids=["deleted-set"],
        max_cost_usd=Decimal("1.00"),
        judge_model_id=snapshot.judge_model_id,
        judge_reasoning=snapshot.judge_reasoning.model_dump(mode="json"),
        questions=[],
    )
    monkeypatch.setattr(improvements.EvaluationRunService, "get_run", AsyncMock(return_value=queued_run))
    monkeypatch.setattr(improvements.EvaluationRunService, "get_attempt_metrics", AsyncMock(return_value={}))
    monkeypatch.setattr(improvements.EvaluationRunService, "get_bulk_activity", AsyncMock(return_value=None))
    monkeypatch.setattr(improvements.eval_run_responses, "get_system_prompt_uses", AsyncMock(return_value={}))
    result = await improvements.evaluate_lab_configurations(
        "lab-session",
        improvements.LabEvaluationRequest(
            candidate_ids=[c.id for c in selected],
            scope=scope,
            max_cost_usd="1.00",
            validation_question_set_ids=["fresh-set"] if fresh else None,
        ),
        Request({"type": "http"}),
        "idempotency",
        principal,
    )
    assert (result.id, result.status) == ("new-run", "queued")
    require_access.assert_awaited_once_with("lab-session", principal.user_id, required_access_level="editor")
    assert queued.await_args.kwargs["judge_agent_id"] == "judge-agent"
    arguments = queued.await_args.kwargs
    assert arguments["judge"].request_overrides == {"max_tokens": 4096}
    assert arguments["judge"].reasoning == snapshot.judge_reasoning
    assert arguments["candidates"][0].request_overrides["selected_tools"] == []
    assert [c.label for c in arguments["candidates"]] == [*[f"Draft {i + 1}" for i in positions], "Baseline"]
    assert len(arguments["candidates"]) == len(selected) + 1
    assert arguments["source_evaluation"]["baseline_candidate_position"] == len(selected)
    assert arguments["candidates"][-1].request_overrides == {"max_tokens": 4096, "temperature": 1.0}
    for shared_read in [database.get_agent, resource_ids, assignments]:
        shared_read.assert_awaited_once()
    assert arguments["question_set_ids"] == (["fresh-set"] if fresh else ["deleted-set"])
    if fresh:
        assert arguments["snapshot_questions"] is None
        assert arguments["source_evaluation"]["validation_question_set_ids"] == ["fresh-set"]
        return
    assert [q.scenario_id for q in arguments["snapshot_questions"]] == (
        ["scenario-a"] if scope == "attempt" else ["scenario-a", "scenario-b"]
    )
    assert [
        mock.model_dump(mode="json") for mock in arguments["snapshot_questions"][0].tool_mocks
    ] == snapshot.tool_mocks
    assert arguments["source_evaluation"] == {
        "run_id": snapshot.run_id,
        "attempt_id": snapshot.attempt_id,
        "session_id": "lab-session",
        "candidate_ids": [c.id for c in selected],
        "scope": scope,
        "baseline_candidate_position": len(selected),
        "source_config_fingerprint": "a" * 64,
    }
    tenant_models.get_model_policy.assert_awaited_once_with("lab-tenant")
    assert [
        (call.args, call.kwargs["require_json_schema"]) for call in tenant_models.resolve_model.await_args_list
    ] == [(("lab-tenant", "openai/gpt-5.4-mini"), False), (("lab-tenant", snapshot.judge_model_id), True)]


@pytest.mark.parametrize(
    "creation_error",
    [
        None,
        EvaluationConfigurationConflict(
            "The agent or its assigned resources changed; start a new comparison before continuing"
        ),
    ],
)
async def test_promotion_creates_the_validated_agent_or_returns_an_actionable_conflict(monkeypatch, creation_error):
    monkeypatch.setattr("agentflow_core.app.agent_lab_promotion.AgentDefinitionStore", lambda db: db)
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    lab = improvements.lab
    conversation = SimpleNamespace(id="lab-session", owner_user_id="lab-owner")
    proposed = lab.AgentLabMessageResponse(
        candidate_id="proposal",
        message_id="proposal-message",
        status="queued",
        content="",
        effective_config=CandidateConfigOverrides(selected_tools=[], skills=[], artifacts=[]),
    )
    candidate = SimpleNamespace(
        id="proposal", agent_id="source-agent", parent_agent_id=None, conversation_id="placeholder"
    )
    # A code-defined or legacy source agent may carry a NULL description; the fork and its response use "".
    source_agent = SimpleNamespace(
        name="Source",
        description=None,
        llm_config={"model": "openai/gpt-5.4", "max_tokens": 16384, "reasoning": {"mode": "effort", "effort": "low"}},
        knowledge_bases=[],
        memory_policy="off",
        kb_retrieval_options=None,
    )
    database = SimpleNamespace(
        get_agent=AsyncMock(return_value=source_agent),
        get_knowledge_bases=AsyncMock(return_value=[]),
        get_guardrails=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(lab, "require_agent_lab_session", AsyncMock(return_value=conversation))
    monkeypatch.setattr(agent_lab_sessions, "require_writable_agent_lab_session", AsyncMock())
    monkeypatch.setattr(
        agent_lab_sessions, "agent_lab_payload", lambda _: {"evaluation_source": source().model_dump(mode="json")}
    )
    monkeypatch.setattr(
        lab.ConversationService, "get_conversation_part", AsyncMock(return_value=SimpleNamespace(extra_metadata={}))
    )
    monkeypatch.setattr(agent_lab_sessions, "stored_message_responses", lambda _: [proposed])
    monkeypatch.setattr(agent_lab_sessions, "stored_candidates", lambda _: [candidate])
    validated = AgentRuntimeOverrides(
        model="openai/gpt-5.4-mini",
        max_tokens=4096,
        reasoning=ReasoningConfig(mode="effort", effort="medium"),
        temperature=0,
    )
    validation = {
        "id": "validation",
        "status": "completed",
        "agent_configuration": {"fingerprint": "a" * 64},
        "questions": [
            {
                "position": 0,
                "scenario_id": None,
                "turns": source().model_dump(mode="json")["turns"],
                "eval_environment": "demo",
                "tool_mocks": [],
                "candidate_attempts": [
                    {
                        "id": f"candidate-{position}",
                        "candidate_position": position,
                        "attempt_number": 1,
                        "status": "completed",
                        "model_id": validated.model,
                        "reasoning": validated.reasoning.model_dump(),
                        "judge_attempts": [
                            {
                                "id": f"judge-{position}",
                                "attempt_number": 1,
                                "status": "completed",
                                "model_id": source().judge_model_id,
                                "reasoning": source().judge_reasoning.model_dump(),
                                "judge_contract": source().judge_contract.model_dump(),
                                "verdict": {"verdict": verdict, "reason": "Evidence"},
                                "turn_verdicts": [{"turn": 1, "verdict": verdict, "reason": "Evidence"}],
                            }
                        ],
                    }
                    for position, verdict in [(0, "pass"), (1, "fail")]
                ],
            }
        ],
    }
    monkeypatch.setattr(
        improvements.lab,
        "require_evaluated_lab_winner",
        AsyncMock(return_value=agent_lab_winner.ValidatedLabWinner(validated, {}, validation, 0, 1)),
    )
    retained = AsyncMock(
        return_value={
            "session_id": "lab-session",
            "candidate_id": "proposal",
            "promotion_receipt_id": "retained-receipt",
        }
    )
    from agentflow_core.app.agent_lab import agent_lab_promotions

    monkeypatch.setattr(agent_lab_promotions, "retain_promotion_evidence", retained)
    monkeypatch.setattr(promotion, "retain_promotion_evidence", retained)
    monkeypatch.setattr(lab, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(promotion, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(promotion, "resolve_candidate_overrides", AsyncMock(return_value=proposed.effective_config))
    monkeypatch.setattr(promotion, "get_active_agent_tool_assignments", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "agentflow_core.app.candidate_config.get_active_agent_tool_assignments", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        promotion,
        "get_prompt_config_service",
        AsyncMock(
            return_value=SimpleNamespace(get_effective_prompt_config=AsyncMock(return_value={"block_ids": ["base"]}))
        ),
    )
    monkeypatch.setattr(promotion, "require_configuration_fingerprint", AsyncMock())
    create = AsyncMock(
        return_value=SimpleNamespace(
            id="new-agent",
            name="Winner",
            description=None,
            metadata={"initial_configuration": {"fingerprint": "c" * 64}},
        )
    )
    create.side_effect = creation_error
    monkeypatch.setattr(promotion.AgentConfigurationService, "create_agent", create)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("lab-owner"), tenant_name="lab-tenant", token_scopes=("agentflow:admin",)
    )
    monkeypatch.setattr(lab, "bind_knowledge_base_scope_authority", AsyncMock())
    monkeypatch.setattr(
        promotion,
        "runtime_knowledge_base_assignment_authorizer",
        AsyncMock(return_value=AsyncMock(return_value=SimpleNamespace(manageable_ids=frozenset()))),
    )
    operation = lab.promote_agent_lab_response(
        lab.AgentLabPromotionRequest(name="Winner"),
        Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
        session_id="lab-session",
        message_id="source-message",
        candidate_id="proposal",
        current_user=principal,
    )
    if creation_error is not None:
        with pytest.raises(HTTPException) as failure:
            await operation
        assert failure.value.status_code == 409
        assert failure.value.detail == str(creation_error)
        create.assert_awaited_once()
        return
    result = await operation
    assert result.agent_id == "new-agent"
    assert result.description == ""
    assert create.await_args.kwargs["description"] == ""
    assert create.await_args.kwargs["creation_metadata"] == {
        "agent_lab_origin": {
            "session_id": "lab-session",
            "candidate_id": "proposal",
            "promotion_receipt_id": "retained-receipt",
        }
    }
    assert retained.await_args.args[0].validated.candidate_position == 0
    assert retained.await_args.args[0].baseline.candidate_position == 1
    assert create.await_args.kwargs["record_initial_configuration"] is True
    assert create.await_args.kwargs["llm_config"] == validated.model_dump(exclude_none=True)
    assert create.await_args.kwargs["tool_ids"] == []
    assert create.await_args.kwargs["block_ids"] == ["base"]
    assert create.await_args.kwargs["clone_source_agent_id"] == "source-agent"
    assert create.await_args.kwargs["clone_source_config_fingerprint"] == "a" * 64
    assert create.await_args.kwargs["clone_source_user_id"] == "lab-owner"
    assert create.await_args.kwargs["parent_ids"] == []


async def test_model_sweep_preserves_draft_identity_and_exact_non_model_settings(monkeypatch):
    """Two prompt drafts may legitimately use the same model/reasoning and remain separate slots."""
    from agentflow_core.app.endpoints import evals

    snapshot = source()
    original = SimpleNamespace(
        id="comparison",
        question_set_ids=["working-set"],
        source_evaluation={
            "run_id": snapshot.run_id,
            "attempt_id": snapshot.attempt_id,
            "session_id": "lab-session",
            "scope": "question_set",
            "candidate_ids": ["draft-a", "draft-b"],
            "source_config_fingerprint": "a" * 64,
        },
        questions=[
            SimpleNamespace(
                candidate_attempts=[
                    SimpleNamespace(
                        candidate_position=i,
                        agent_id="original-agent",
                        label=f"Candidate {i + 1}",
                        request_overrides={
                            "max_tokens": 4096,
                            "prompt_blocks": [{"name": f"draft-{i}", "body": "Verify"}],
                        },
                    )
                    for i in range(2)
                ]
            )
        ],
    )
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=original))
    monkeypatch.setattr(
        evals.EvaluationRunService, "get_judge_request_overrides", AsyncMock(return_value={"max_tokens": 4096})
    )
    request = evals.EvaluationRunCreateRequest(
        source_run_id="comparison",
        agent_id="original-agent",
        question_set_ids=["working-set"],
        candidates=[
            {
                "model_id": snapshot.judge_model_id,
                "reasoning": {"mode": "effort", "effort": effort},
                "source_candidate_position": i,
            }
            for i, effort in ((1, "low"), (0, "low"), (1, "high"))
        ],
    )
    configurations, judge, lineage, saved_configuration = await run_again_configurations(request)
    assert saved_configuration is None
    assert [c.label for c in configurations] == ["Candidate 2", "Candidate 1", "Candidate 2"]
    assert [c.request_overrides["prompt_blocks"][0]["name"] for c in configurations] == [
        "draft-1",
        "draft-0",
        "draft-1",
    ]
    assert lineage["candidate_ids"] == ["draft-b", "draft-a", "draft-b"]
    assert lineage["source_config_fingerprint"] == "a" * 64
    assert judge == {"max_tokens": 4096}
    original.questions[0].candidate_attempts[1].request_overrides["temperature"] = 0
    with pytest.raises(HTTPException, match="Inherited settings cannot run") as incompatible:
        await run_again_configurations(request)
    assert incompatible.value.status_code == 422
    original.questions[0].candidate_attempts[1].request_overrides.pop("temperature")
    request.candidates[0].source_candidate_position = None
    with pytest.raises(HTTPException, match="source draft") as failure:
        await run_again_configurations(request)
    assert failure.value.status_code == 422
