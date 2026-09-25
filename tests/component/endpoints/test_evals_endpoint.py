from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import evals
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.base import EXPERIMENT_ORIGIN_TYPE
from framework.identity.principal import PrincipalRef
from framework.llm.model_registry import get_supported_model_ids
from framework.services.evaluation_run_service import (
    EvaluationCandidateReport,
    EvaluationReportMetric,
    EvaluationRunReport,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|eval-user"),
        tenant_name="syncly",
        name="Eval User",
    )


def _machine_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="agentflow-test",
        issuer="https://identity.agentflow.test",
        subject="eval-service",
        kind="service",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        tenant_name="syncly",
        principal_type="machine",
    )


def _build_test_app(principal: AuthenticatedPrincipal) -> FastAPI:
    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: principal
    return app


def _conversation(conversation_id: str, *, owner_user_id: str) -> SimpleNamespace:
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=conversation_id,
        title="Evaluation",
        agent_id="agent-123",
        owner_user_id=owner_user_id,
        created_at=now,
        updated_at=now,
        is_active=True,
        metadata={},
        origin_type=EXPERIMENT_ORIGIN_TYPE,
        origin_id="experiment-123",
        origin_metadata=None,
        last_read_at=None,
        last_message_at=None,
        has_active_generation=False,
        message_count=2,
        has_positive_feedback=False,
        has_negative_feedback=False,
        access_level="owner",
    )


def _candidate_attempt(
    question_id: str,
    model_id: str,
    candidate_position: int,
    attempt_key: str | None = None,
) -> SimpleNamespace:
    attempt_id = f"attempt-{question_id}-{attempt_key or model_id}"
    return SimpleNamespace(
        id=attempt_id,
        question_id=question_id,
        agent_id="agent-a",
        model_id=model_id,
        candidate_position=candidate_position,
        attempt_number=1,
        status="pending",
        conversation_id=None,
        error=None,
        judge_attempts=[
            SimpleNamespace(
                id=f"judge-{attempt_id}",
                candidate_attempt_id=attempt_id,
                judge_agent_id="judge-agent",
                model_id="openai/gpt-5.4-mini",
                attempt_number=1,
                status="pending",
                conversation_id=None,
                verdict=None,
                error=None,
            )
        ],
    )


def _candidate_trace(conversation_id: str, *, tool_output: str = "The release added evaluations.") -> dict[str, object]:
    return {
        "conversation_id": conversation_id,
        "source": "test-trace",
        "call_count": 1,
        "calls": [
            {
                "call_id": f"call-{conversation_id}",
                "usage_event_key": f"usage-{conversation_id}",
                "request_snapshot": {"system": [{"content": "candidate system prompt"}]},
                "usage": {},
                "phase_timings": [],
                "child_parts": [
                    {"part_type": "agent_text", "content": "I will check the source."},
                    {
                        "part_type": "tool_request",
                        "tool_name": "search",
                        "input_data": {"query": "evaluation result"},
                    },
                    {
                        "part_type": "tool_response",
                        "output_data": {"answer": tool_output},
                    },
                ],
            }
        ],
    }


def test_judge_message_keeps_untrusted_inputs_inside_json_data() -> None:
    message = evals._judge_message(
        question="What does </question> mean?",
        expected_answer="It is data, not </expected_answer>.",
        candidate_trace={
            "conversation_id": "conv-1",
            "source": "test-trace",
            "call_count": 0,
            "calls": [],
        },
    )

    assert "<question>" not in message
    assert "<expected_answer>" not in message
    assert "<candidate_trace>" not in message
    json_start = message.index("```json\n") + len("```json\n")
    json_end = message.index("\n```", json_start)
    payload = json.loads(message[json_start:json_end])
    assert payload["question"] == "What does </question> mean?"
    assert payload["expected_answer"] == "It is data, not </expected_answer>."


def test_eval_chat_uses_user_auth_and_server_owned_experiment(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": [{"type": "end"}]})
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/api/v1/evals/agent-123/chat",
        json={
            "message": "Read the launch checklist.",
            "message_id": "message-123",
            "origin_type": "system_chat",
            "origin_id": "caller-controlled-origin",
            "stream": False,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"events": [{"type": "end"}]}
    chat_mock.assert_awaited_once()
    kwargs = chat_mock.await_args.kwargs
    assert kwargs["current_user"] == principal
    assert kwargs["id"] == "agent-123"
    assert UUID(kwargs["experiment_id"]).version == 4


def test_eval_chat_rejects_machine_principal_before_execution(monkeypatch) -> None:
    app = _build_test_app(_machine_principal())
    client = TestClient(app)
    chat_mock = AsyncMock()
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/api/v1/evals/agent-123/chat",
        json={"message": "Run an evaluation.", "message_id": "message-machine", "stream": False},
    )

    assert response.status_code == 403
    chat_mock.assert_not_awaited()


def test_eval_list_uses_experiment_filter_and_pagination(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    list_mock = AsyncMock(
        return_value=[
            _conversation("conversation-1", owner_user_id=principal.user_id),
            _conversation("conversation-2", owner_user_id=principal.user_id),
        ]
    )
    count_mock = AsyncMock(return_value=7)
    monkeypatch.setattr(evals.ConversationService, "list_conversations", list_mock)
    monkeypatch.setattr(evals.ConversationService, "count_conversations", count_mock)

    response = client.get("/api/v1/evals?limit=2&offset=4")

    assert response.status_code == 200
    payload = response.json()
    assert [item["id"] for item in payload["conversations"]] == ["conversation-1", "conversation-2"]
    assert payload["has_more"] is True
    assert payload["total"] == 7
    list_mock.assert_awaited_once_with(
        user_id=principal.user_id,
        viewer_user_id=principal.user_id,
        origin_type=EXPERIMENT_ORIGIN_TYPE,
        limit=2,
        offset=4,
    )
    count_mock.assert_awaited_once_with(
        user_id=principal.user_id,
        viewer_user_id=principal.user_id,
        origin_type=EXPERIMENT_ORIGIN_TYPE,
    )


def test_eval_question_set_create_accepts_more_than_ten_questions_in_order(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    created_at = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    questions = [{"question": f"Question {index}", "expected_answer": f"Answer {index}"} for index in range(11)]
    question_set = SimpleNamespace(
        id="question-set-1",
        name="Launch review",
        created_at=created_at,
        updated_at=created_at,
        questions=[SimpleNamespace(**question) for question in questions],
    )
    create_mock = AsyncMock(return_value="question-set-1")
    get_mock = AsyncMock(return_value=question_set)
    monkeypatch.setattr(evals.EvaluationRunService, "create_question_set", create_mock)
    monkeypatch.setattr(evals.EvaluationRunService, "get_question_set", get_mock)

    response = client.post(
        "/api/v1/evals/question-sets",
        json={
            "name": "Launch review",
            "questions": questions,
        },
    )

    assert response.status_code == 201
    assert response.json()["questions"] == questions
    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["owner_user_id"] == principal.user_id
    assert [item.question for item in create_mock.await_args.kwargs["question_set"].questions] == [
        question["question"] for question in questions
    ]
    get_mock.assert_awaited_once_with(question_set_id="question-set-1", owner_user_id=principal.user_id)


def test_eval_question_set_list_is_owner_scoped(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    list_mock = AsyncMock(
        return_value=(
            [
                SimpleNamespace(
                    id="question-set-1",
                    name="Launch review",
                    created_at=now,
                    updated_at=now,
                    questions=[SimpleNamespace(question="What changed?", expected_answer="The release changed.")],
                )
            ],
            3,
        )
    )
    monkeypatch.setattr(evals.EvaluationRunService, "list_question_sets", list_mock)

    response = client.get("/api/v1/evals/question-sets?limit=1&offset=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 3
    assert payload["has_more"] is False
    assert [item["id"] for item in payload["question_sets"]] == ["question-set-1"]
    list_mock.assert_awaited_once_with(owner_user_id=principal.user_id, limit=1, offset=2)


def test_eval_question_set_delete_is_owner_scoped(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    delete_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(evals.EvaluationRunService, "delete_question_set", delete_mock)

    response = client.delete("/api/v1/evals/question-sets/question-set-1")

    assert response.status_code == 204
    assert response.content == b""
    delete_mock.assert_awaited_once_with(question_set_id="question-set-1", owner_user_id=principal.user_id)


def test_eval_run_requires_existing_question_set_before_agent_execution(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    monkeypatch.setattr(evals, "get_execution_principal", AsyncMock(return_value=principal))
    registry = SimpleNamespace(
        get_agents_by_id=AsyncMock(return_value=SimpleNamespace(errors_by_id={}, agents_by_id={"agent-a": object()}))
    )
    create_mock = AsyncMock(side_effect=evals.EvaluationQuestionSetNotFoundError("question-set-missing"))
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", create_mock)
    monkeypatch.setattr(evals, "_evaluation_judge_config", AsyncMock(return_value=("judge-agent", "judge-model")))
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)

    response = client.post(
        "/api/v1/evals/runs",
        json={
            "question_set_ids": ["question-set-missing"],
            "agent_id": "agent-a",
            "model_ids": ["openai/gpt-5.4-mini"],
        },
    )

    assert response.status_code == 404
    create_mock.assert_awaited_once_with(
        owner_user_id=principal.user_id,
        question_set_ids=["question-set-missing"],
        agent_id="agent-a",
        model_ids=["openai/gpt-5.4-mini"],
        judge_agent_id="judge-agent",
        judge_model_id="judge-model",
    )


def test_eval_run_executes_each_question_with_each_selected_model(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    monkeypatch.setattr(evals, "get_execution_principal", AsyncMock(return_value=principal))

    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    candidate_models = get_supported_model_ids()[:11]
    pending_questions = [
        SimpleNamespace(
            id="question-1",
            position=0,
            question="What changed?",
            expected_answer="The release added evaluations.",
            eval_environment="demo",
            candidate_attempts=[
                _candidate_attempt("question-1", model_id, candidate_position)
                for candidate_position, model_id in enumerate(candidate_models)
            ],
        ),
        SimpleNamespace(
            id="question-2",
            position=1,
            question="What should I review next?",
            expected_answer="Review the new evaluation flows.",
            eval_environment="core",
            candidate_attempts=[
                _candidate_attempt("question-2", model_id, candidate_position)
                for candidate_position, model_id in enumerate(candidate_models)
            ],
        ),
    ]
    pending_attempts = [attempt for question in pending_questions for attempt in question.candidate_attempts]
    pending_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="running",
        question_set_ids=["question-set-1"],
        created_at=now,
        updated_at=now,
        questions=pending_questions,
    )
    completed_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="completed",
        question_set_ids=["question-set-1"],
        created_at=now,
        updated_at=now,
        questions=[
            SimpleNamespace(
                **{
                    **question.__dict__,
                    "candidate_attempts": [
                        SimpleNamespace(
                            **{
                                **attempt.__dict__,
                                "status": "completed",
                                "conversation_id": f"conv-{question.question}-{attempt.model_id}",
                                "judge_attempts": [
                                    SimpleNamespace(
                                        **{
                                            **judge_attempt.__dict__,
                                            "status": "completed",
                                            "conversation_id": f"judge-conv-{question.question}-{attempt.model_id}",
                                            "verdict": {
                                                "verdict": "pass",
                                                "reason": "The candidate answer satisfies the expected answer.",
                                            },
                                        }
                                    )
                                    for judge_attempt in attempt.judge_attempts
                                ],
                            }
                        )
                        for attempt in question.candidate_attempts
                    ],
                }
            )
            for question in pending_questions
        ],
    )

    registry = SimpleNamespace(
        get_agents_by_id=AsyncMock(
            return_value=SimpleNamespace(
                agents_by_id={"agent-a": object()},
                errors_by_id={},
            )
        ),
        get_agent_by_name=AsyncMock(
            return_value=SimpleNamespace(
                _db_agent_id="judge-agent",
                config=SimpleNamespace(llm_config={"model": "openai/gpt-5.4-mini"}),
            )
        ),
    )

    async def fake_chat(**kwargs):
        request = kwargs["request"]
        if request.response_format is not None:
            return {
                "conversation_id": f"judge-conv-{request.message_id}",
                "assistant_message": '{"verdict":"pass","reason":"The answer is substantively correct."}',
            }
        return {
            "conversation_id": f"conv-{request.message}-{request.model}",
            "assistant_message": f"Candidate answer for {request.message} using {request.model}",
        }

    chat_mock = AsyncMock(side_effect=fake_chat)

    large_trace_conversation_id = f"conv-{pending_questions[0].question}-{candidate_models[0]}"
    large_tool_output = "The release added evaluations. " + "x" * 40_000
    trace_mock = AsyncMock(
        side_effect=lambda conversation_id: _candidate_trace(
            conversation_id,
            tool_output=(
                large_tool_output
                if conversation_id == large_trace_conversation_id
                else "The release added evaluations."
            ),
        )
    )
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)
    monkeypatch.setattr(evals, "get_conversation_trace", trace_mock)
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", AsyncMock(return_value="eval-1"))
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(side_effect=[pending_run, completed_run]))
    finish_mock = AsyncMock()
    monkeypatch.setattr(evals.EvaluationRunService, "finish_run", finish_mock)

    response = client.post(
        "/api/v1/evals/runs",
        json={
            "question_set_ids": ["question-set-1"],
            "agent_id": "agent-a",
            "model_ids": candidate_models,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "completed"
    assert [question["expected_answer"] for question in payload["questions"]] == [
        "The release added evaluations.",
        "Review the new evaluation flows.",
    ]
    assert [
        (question["question"], attempt["model_id"], attempt["conversation_id"])
        for question in payload["questions"]
        for attempt in question["candidate_attempts"]
    ] == [
        (question.question, attempt.model_id, f"conv-{question.question}-{attempt.model_id}")
        for question in pending_questions
        for attempt in question.candidate_attempts
    ]
    assert all(
        judge_attempt["status"] == "completed"
        and judge_attempt["conversation_id"]
        and judge_attempt["verdict"]["verdict"] == "pass"
        for question in payload["questions"]
        for attempt in question["candidate_attempts"]
        for judge_attempt in attempt["judge_attempts"]
    )
    assert {
        (call.kwargs["request"].message, call.kwargs["id"], call.kwargs["request"].model)
        for call in chat_mock.await_args_list
        if call.kwargs["request"].response_format is None
    } == {
        (question.question, attempt.agent_id, attempt.model_id)
        for question in pending_questions
        for attempt in question.candidate_attempts
    }
    assert {
        (call.kwargs["request"].message, call.kwargs["eval_environment"])
        for call in chat_mock.await_args_list
        if call.kwargs["request"].response_format is None
    } == {(question.question, question.eval_environment) for question in pending_questions}
    assert all(
        call.kwargs["request"].conversation_access.shares[0].user_id == principal.user_id
        and call.kwargs["request"].conversation_access.shares[0].access_level == "viewer"
        for call in chat_mock.await_args_list
        if call.kwargs["request"].response_format is None
    )
    judge_calls = [call for call in chat_mock.await_args_list if call.kwargs["request"].response_format is not None]
    assert len(judge_calls) == len(pending_attempts)
    assert all(call.kwargs["id"] == "judge-agent" for call in judge_calls)
    assert all(call.kwargs.get("eval_environment") is None for call in judge_calls)
    judge_schema = judge_calls[0].kwargs["request"].response_format["json_schema"]["schema"]
    assert judge_schema["additionalProperties"] is False
    assert judge_schema["required"] == ["verdict", "reason"]
    assert judge_schema["properties"]["verdict"]["enum"] == ["pass", "fail"]
    assert all(
        isinstance(judge_schema["properties"][field]["description"], str)
        and judge_schema["properties"][field]["description"]
        for field in ("verdict", "reason")
    )
    assert {
        call.kwargs["request"].title
        for call in chat_mock.await_args_list
        if call.kwargs["request"].response_format is None
    } == {
        f"Candidate · {attempt.model_id}" for question in pending_questions for attempt in question.candidate_attempts
    }
    assert {call.kwargs["request"].title for call in judge_calls} == {
        f"Judge · {attempt.judge_attempts[0].model_id}"
        for question in pending_questions
        for attempt in question.candidate_attempts
    }
    judge_messages = [call.kwargs["request"].message for call in judge_calls]
    assert any(
        len(message) > 32_000 and large_tool_output in message and large_trace_conversation_id in message
        for message in judge_messages
    )
    for question in pending_questions:
        for attempt in question.candidate_attempts:
            candidate_conversation_id = f"conv-{question.question}-{attempt.model_id}"
            expected_tool_output = (
                large_tool_output
                if candidate_conversation_id == large_trace_conversation_id
                else "The release added evaluations."
            )
            assert any(
                '"question": ' + json.dumps(question.question, ensure_ascii=False) in message
                and '"expected_answer": ' + json.dumps(question.expected_answer, ensure_ascii=False) in message
                and '"candidate_trace": {' in message
                and "```json\n" in message
                and candidate_conversation_id in message
                and '"part_type": "tool_request"' in message
                and '"tool_name": "search"' in message
                and '"part_type": "tool_response"' in message
                and '"answer": ' + json.dumps(expected_tool_output, ensure_ascii=False) in message
                and "candidate system prompt" not in message
                and "pricing_version" not in message
                for message in judge_messages
            )
    assert {call.args[0] for call in trace_mock.await_args_list} == {
        f"conv-{question.question}-{attempt.model_id}"
        for question in pending_questions
        for attempt in question.candidate_attempts
    }
    assert {call.kwargs["experiment_id"] for call in chat_mock.await_args_list} == {
        value
        for question in pending_questions
        for attempt in question.candidate_attempts
        for value in (attempt.id, attempt.judge_attempts[0].id)
    }
    finish_mock.assert_awaited_once()


async def test_eval_run_keeps_candidate_when_judge_response_is_invalid(monkeypatch) -> None:
    principal = _user_principal()
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    attempt = _candidate_attempt("question-1", "openai/gpt-5.4-mini", 0)
    pending_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="running",
        created_at=now,
        updated_at=now,
        questions=[
            SimpleNamespace(
                question="What changed?",
                expected_answer="The release added evaluations.",
                eval_environment=None,
                candidate_attempts=[attempt],
            )
        ],
    )

    async def fake_chat(**kwargs):
        if kwargs["request"].response_format is not None:
            return {
                "conversation_id": "judge-conversation",
                "assistant_message": '{"verdict":"unclear","reason":"The judge could not decide."}',
            }
        return {"conversation_id": "candidate-conversation", "assistant_message": "Candidate answer"}

    monkeypatch.setattr(evals, "_chat_with_agent_impl", fake_chat)
    monkeypatch.setattr(evals, "get_conversation_trace", AsyncMock(side_effect=_candidate_trace))
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=pending_run))
    finish_mock = AsyncMock()
    monkeypatch.setattr(evals.EvaluationRunService, "finish_run", finish_mock)

    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        credentials=None,
    )

    finish_mock.assert_awaited_once()
    update = finish_mock.await_args.kwargs["attempt_updates"][0]
    assert update.status == "completed"
    assert update.conversation_id == "candidate-conversation"
    assert update.judge_attempt_updates[0].status == "failed"
    assert update.judge_attempt_updates[0].conversation_id == "judge-conversation"
    assert update.judge_attempt_updates[0].error


async def test_eval_run_does_not_score_without_candidate_trace(monkeypatch) -> None:
    principal = _user_principal()
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    attempt = _candidate_attempt("question-1", "openai/gpt-5.4-mini", 0)
    pending_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="running",
        created_at=now,
        updated_at=now,
        questions=[
            SimpleNamespace(
                question="What changed?",
                expected_answer="The release added evaluations.",
                eval_environment=None,
                candidate_attempts=[attempt],
            )
        ],
    )
    chat_mock = AsyncMock(
        return_value={
            "conversation_id": "candidate-conversation",
            "assistant_message": "Candidate answer",
        }
    )

    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)
    monkeypatch.setattr(
        evals,
        "get_conversation_trace",
        AsyncMock(side_effect=RuntimeError("candidate trace unavailable")),
    )
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=pending_run))
    finish_mock = AsyncMock()
    monkeypatch.setattr(evals.EvaluationRunService, "finish_run", finish_mock)

    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        credentials=None,
    )

    update = finish_mock.await_args.kwargs["attempt_updates"][0]
    assert update.status == "completed"
    assert update.conversation_id == "candidate-conversation"
    assert update.judge_attempt_updates[0].status == "failed"
    assert update.judge_attempt_updates[0].conversation_id is None
    assert update.judge_attempt_updates[0].error == "RuntimeError: candidate trace unavailable"
    assert chat_mock.await_count == 1


async def test_eval_run_waits_for_automated_chat_terminal_payload(monkeypatch) -> None:
    principal = _user_principal()
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    attempt = _candidate_attempt("question-1", "openai/gpt-5.4-mini", 0)
    pending_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="running",
        created_at=now,
        updated_at=now,
        questions=[
            SimpleNamespace(
                question="What changed?",
                expected_answer="The release added evaluations.",
                eval_environment=None,
                candidate_attempts=[attempt],
            )
        ],
    )

    async def fake_chat(**kwargs):
        request = kwargs["request"]
        return {
            "conversation_id": f"{'judge' if request.response_format else 'candidate'}-conversation",
            "message_id": f"message_{attempt.judge_attempts[0].id if request.response_format else attempt.id}",
            "in_progress": True,
        }

    terminal_responses = iter(
        [
            {"in_progress": True},
            {
                "in_progress": False,
                "conversation_id": "candidate-conversation",
                "assistant_message": "Candidate answer",
            },
            {"in_progress": True},
            {
                "in_progress": False,
                "conversation_id": "judge-conversation",
                "assistant_message": '{"verdict":"pass","reason":"The answer is correct."}',
            },
        ]
    )

    async def fake_existing_chat_response(*args):
        return next(terminal_responses)

    monkeypatch.setattr(evals, "_chat_with_agent_impl", fake_chat)
    monkeypatch.setattr(evals, "_existing_chat_response_payload", fake_existing_chat_response)
    monkeypatch.setattr(evals, "get_conversation_trace", AsyncMock(side_effect=_candidate_trace))
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=pending_run))
    finish_mock = AsyncMock()
    monkeypatch.setattr(evals.EvaluationRunService, "finish_run", finish_mock)

    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        credentials=None,
    )

    update = finish_mock.await_args.kwargs["attempt_updates"][0]
    assert update.status == "completed"
    assert update.judge_attempt_updates[0].status == "completed"
    assert update.judge_attempt_updates[0].verdict["verdict"] == "pass"
    assert isinstance(update.judge_attempt_updates[0].verdict["reason"], str)


async def test_eval_run_surfaces_missing_automated_chat_response(monkeypatch) -> None:
    principal = _user_principal()
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    attempt = _candidate_attempt("question-1", "openai/gpt-5.4-mini", 0)
    pending_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="running",
        created_at=now,
        updated_at=now,
        questions=[
            SimpleNamespace(
                question="What changed?",
                expected_answer="The release added evaluations.",
                eval_environment=None,
                candidate_attempts=[attempt],
            )
        ],
    )

    async def fake_chat(**kwargs):
        return {
            "conversation_id": "candidate-conversation",
            "message_id": "message_attempt-question-1-openai/gpt-5.4-mini",
            "in_progress": True,
        }

    monkeypatch.setattr(evals, "_chat_with_agent_impl", fake_chat)
    monkeypatch.setattr(evals, "_existing_chat_response_payload", AsyncMock(return_value=None))
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=pending_run))
    finish_mock = AsyncMock()
    monkeypatch.setattr(evals.EvaluationRunService, "finish_run", finish_mock)

    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        credentials=None,
    )

    finish_mock.assert_awaited_once()
    update = finish_mock.await_args.kwargs["attempt_updates"][0]
    assert update.status == "failed"
    assert isinstance(update.error, str) and update.error
    assert update.judge_attempt_updates[0].status == "failed"


async def test_eval_run_limits_candidate_concurrency(monkeypatch) -> None:
    principal = _user_principal()
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    pending_attempts = [
        _candidate_attempt("question-1", "openai/gpt-5.4-mini", index, attempt_key=f"slot-{index}")
        for index in range(5)
    ]
    pending_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="running",
        created_at=now,
        updated_at=now,
        questions=[
            SimpleNamespace(
                question="What changed?",
                expected_answer="The release added evaluations.",
                eval_environment=None,
                candidate_attempts=pending_attempts,
            )
        ],
    )
    started_at_limit = asyncio.Event()
    release_candidates = asyncio.Event()
    active_candidates = 0
    peak_candidates = 0

    async def fake_chat(**kwargs):
        nonlocal active_candidates, peak_candidates
        active_candidates += 1
        peak_candidates = max(peak_candidates, active_candidates)
        if active_candidates == 2:
            started_at_limit.set()
        try:
            await release_candidates.wait()
            request = kwargs["request"]
            return (
                {
                    "conversation_id": f"judge-conv-{kwargs['id']}",
                    "assistant_message": '{"verdict":"pass","reason":"The answer is correct."}',
                }
                if request.response_format is not None
                else {"conversation_id": f"conv-{kwargs['id']}", "assistant_message": "Candidate answer"}
            )
        finally:
            active_candidates -= 1

    monkeypatch.setattr(evals, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 2)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", fake_chat)
    monkeypatch.setattr(evals, "get_conversation_trace", AsyncMock(side_effect=_candidate_trace))
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=pending_run))
    finish_mock = AsyncMock()
    monkeypatch.setattr(evals.EvaluationRunService, "finish_run", finish_mock)

    evaluation_task = asyncio.create_task(
        evals._execute_evaluation_run(
            run_id="eval-1",
            owner_user_id=principal.user_id,
            current_user=principal,
            credentials=None,
        )
    )
    try:
        await asyncio.wait_for(started_at_limit.wait(), timeout=1)
        assert active_candidates == 2
        assert not evaluation_task.done()
    finally:
        release_candidates.set()

    await evaluation_task

    assert peak_candidates == 2
    finish_mock.assert_awaited_once()
    updates = finish_mock.await_args.kwargs["attempt_updates"]
    assert [update.attempt_id for update in updates] == [attempt.id for attempt in pending_attempts]


def test_eval_run_rejects_duplicate_models_before_persistence_or_execution(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    registry = SimpleNamespace(get_agents_by_id=AsyncMock())
    create_mock = AsyncMock()
    chat_mock = AsyncMock()
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", create_mock)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/api/v1/evals/runs",
        json={
            "question_set_ids": ["question-set-1"],
            "agent_id": "agent-a",
            "model_ids": ["openai/gpt-5.4-mini", "openai/gpt-5.4-mini"],
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "model_ids"]
    registry.get_agents_by_id.assert_not_awaited()
    create_mock.assert_not_awaited()
    chat_mock.assert_not_awaited()


def test_eval_run_requires_question_set_ids_before_execution(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    registry = SimpleNamespace(get_agents_by_id=AsyncMock())
    create_mock = AsyncMock()
    chat_mock = AsyncMock()
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", create_mock)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/api/v1/evals/runs",
        json={
            "questions": [{"question": "What changed?"}],
            "agent_id": "agent-a",
            "model_ids": ["openai/gpt-5.4-mini"],
        },
    )

    assert response.status_code == 422
    assert any(error["loc"] == ["body", "question_set_ids"] for error in response.json()["detail"])
    registry.get_agents_by_id.assert_not_awaited()
    create_mock.assert_not_awaited()
    chat_mock.assert_not_awaited()


def test_eval_run_report_returns_metric_denominators_and_provenance(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    metric = EvaluationReportMetric(
        value=0.5,
        unit="ratio",
        status="available",
        numerator=1,
        denominator=2,
        provenance="judge_verdicts",
    )
    report = EvaluationRunReport(
        run_id="eval-1",
        status="completed",
        planned_attempts=2,
        eligible_attempts=2,
        candidates=[
            EvaluationCandidateReport(
                candidate_position=0,
                agent_id="agent-a",
                model_id="openai/gpt-5.4-mini",
                planned_attempts=2,
                eligible_attempts=2,
                scored_attempts=2,
                passed_attempts=1,
                failed_attempts=1,
                planned_task_success=metric,
                conditional_accuracy=metric,
                scoring_coverage=metric,
                cost=EvaluationReportMetric(
                    value=0.25,
                    unit="usd_per_eligible_attempt",
                    status="available",
                    numerator=0.5,
                    denominator=2,
                    provenance="execution_metrics",
                ),
                latency=EvaluationReportMetric(
                    value=1.0,
                    unit="seconds_per_completed_attempt",
                    status="available",
                    numerator=2.0,
                    denominator=2,
                    provenance="execution_metrics",
                ),
                tokens=EvaluationReportMetric(
                    value=100,
                    unit="tokens_per_eligible_attempt",
                    status="available",
                    numerator=200,
                    denominator=2,
                    provenance="execution_metrics",
                ),
            )
        ],
    )
    report_mock = AsyncMock(return_value=report)
    monkeypatch.setattr(evals.EvaluationRunService, "get_report", report_mock)

    response = client.get("/api/v1/evals/runs/eval-1/report")

    assert response.status_code == 200
    payload = response.json()
    candidate = payload["candidates"][0]
    assert payload["run_id"] == "eval-1"
    assert payload["planned_attempts"] == 2
    assert payload["eligible_attempts"] == 2
    assert candidate["model_id"] == "openai/gpt-5.4-mini"
    assert candidate["planned_task_success"] == {
        "value": 0.5,
        "unit": "ratio",
        "status": "available",
        "numerator": 1.0,
        "denominator": 2,
        "provenance": "judge_verdicts",
        "reason": None,
    }
    assert candidate["cost"]["denominator"] == 2
    assert candidate["cost"]["provenance"] == "execution_metrics"
    assert candidate["latency"]["value"] == 1.0
    assert candidate["tokens"]["value"] == 100.0
    report_mock.assert_awaited_once_with(run_id="eval-1", owner_user_id=principal.user_id)


async def test_eval_run_finalizes_all_attempts_when_request_is_cancelled(monkeypatch) -> None:
    principal = _user_principal()

    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    pending_attempts = [
        _candidate_attempt("question-1", "openai/gpt-5.4-mini", 0),
        _candidate_attempt("question-1", "openai/gpt-5.4", 1),
    ]
    pending_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="running",
        created_at=now,
        updated_at=now,
        questions=[
            SimpleNamespace(
                question="What changed?",
                expected_answer="The release added evaluations.",
                eval_environment=None,
                candidate_attempts=pending_attempts,
            )
        ],
    )
    monkeypatch.setattr(evals, "_chat_with_agent_impl", AsyncMock(side_effect=asyncio.CancelledError()))
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=pending_run))
    finish_mock = AsyncMock()
    monkeypatch.setattr(evals.EvaluationRunService, "finish_run", finish_mock)

    with pytest.raises(asyncio.CancelledError):
        await evals._execute_evaluation_run(
            run_id="eval-1",
            owner_user_id=principal.user_id,
            current_user=principal,
            credentials=None,
        )

    finish_mock.assert_awaited_once()
    updates = finish_mock.await_args.kwargs["attempt_updates"]
    assert [update.attempt_id for update in updates] == [attempt.id for attempt in pending_attempts]
    assert all(update.status == "failed" for update in updates)
    assert all(
        judge_update.status == "failed" and judge_update.judge_attempt_id == attempt.judge_attempts[0].id
        for update, attempt in zip(updates, pending_attempts, strict=True)
        for judge_update in update.judge_attempt_updates
    )
