from __future__ import annotations

import asyncio
from datetime import datetime, timezone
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


def test_eval_run_executes_each_question_with_each_selected_model(monkeypatch) -> None:
    principal = _user_principal()
    app = _build_test_app(principal)
    client = TestClient(app)
    monkeypatch.setattr(evals, "get_execution_principal", AsyncMock(return_value=principal))

    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    pending_questions = [
        SimpleNamespace(
            id="question-1",
            position=0,
            question="What changed?",
            expected_answer="The release added evaluations.",
            candidate_attempts=[
                SimpleNamespace(
                    id=f"attempt-1-{model_id}",
                    question_id="question-1",
                    agent_id="agent-a",
                    model_id=model_id,
                    candidate_position=candidate_position,
                    attempt_number=1,
                    status="pending",
                    conversation_id=None,
                    error=None,
                )
                for candidate_position, model_id in enumerate(("openai/gpt-5.4-mini", "openai/gpt-5.4"))
            ],
        ),
        SimpleNamespace(
            id="question-2",
            position=1,
            question="What should I review next?",
            expected_answer="Review the new evaluation flows.",
            candidate_attempts=[
                SimpleNamespace(
                    id=f"attempt-2-{model_id}",
                    question_id="question-2",
                    agent_id="agent-a",
                    model_id=model_id,
                    candidate_position=candidate_position,
                    attempt_number=1,
                    status="pending",
                    conversation_id=None,
                    error=None,
                )
                for candidate_position, model_id in enumerate(("openai/gpt-5.4-mini", "openai/gpt-5.4"))
            ],
        ),
    ]
    pending_attempts = [attempt for question in pending_questions for attempt in question.candidate_attempts]
    pending_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="running",
        created_at=now,
        updated_at=now,
        questions=pending_questions,
    )
    completed_run = SimpleNamespace(
        id="eval-1",
        owner_user_id=principal.user_id,
        status="completed",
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
        )
    )

    async def fake_chat(**kwargs):
        return {"conversation_id": f"conv-{kwargs['request'].message}-{kwargs['request'].model}"}

    chat_mock = AsyncMock(side_effect=fake_chat)
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", AsyncMock(return_value="eval-1"))
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(side_effect=[pending_run, completed_run]))
    finish_mock = AsyncMock()
    monkeypatch.setattr(evals.EvaluationRunService, "finish_run", finish_mock)

    response = client.post(
        "/api/v1/evals/runs",
        json={
            "questions": [
                {
                    "question": "What changed?",
                    "expected_answer": "The release added evaluations.",
                },
                {
                    "question": "What should I review next?",
                    "expected_answer": "Review the new evaluation flows.",
                },
            ],
            "agent_id": "agent-a",
            "model_ids": ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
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
    assert {
        (call.kwargs["request"].message, call.kwargs["id"], call.kwargs["request"].model)
        for call in chat_mock.await_args_list
    } == {
        (question.question, attempt.agent_id, attempt.model_id)
        for question in pending_questions
        for attempt in question.candidate_attempts
    }
    assert {call.kwargs["experiment_id"] for call in chat_mock.await_args_list} == {
        attempt.id for attempt in pending_attempts
    }
    finish_mock.assert_awaited_once()


async def test_eval_run_limits_candidate_concurrency(monkeypatch) -> None:
    principal = _user_principal()
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    pending_attempts = [
        SimpleNamespace(id=f"attempt-{index}", agent_id="agent-a", model_id="openai/gpt-5.4-mini") for index in range(5)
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
            return {"conversation_id": f"conv-{kwargs['id']}"}
        finally:
            active_candidates -= 1

    monkeypatch.setattr(evals, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 2)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", fake_chat)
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
            "questions": [
                {
                    "question": "What changed?",
                    "expected_answer": "The release added evaluations.",
                }
            ],
            "agent_id": "agent-a",
            "model_ids": ["openai/gpt-5.4-mini", "openai/gpt-5.4-mini"],
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "model_ids"]
    registry.get_agents_by_id.assert_not_awaited()
    create_mock.assert_not_awaited()
    chat_mock.assert_not_awaited()


def test_eval_run_rejects_missing_expected_answer_before_execution(monkeypatch) -> None:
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
    assert response.json()["detail"][0]["loc"] == ["body", "questions", 0, "expected_answer"]
    registry.get_agents_by_id.assert_not_awaited()
    create_mock.assert_not_awaited()
    chat_mock.assert_not_awaited()


async def test_eval_run_finalizes_all_attempts_when_request_is_cancelled(monkeypatch) -> None:
    principal = _user_principal()

    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    pending_attempts = [
        SimpleNamespace(id="attempt-a", agent_id="agent-a", model_id="openai/gpt-5.4-mini"),
        SimpleNamespace(id="attempt-b", agent_id="agent-a", model_id="openai/gpt-5.4"),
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
    assert [update.attempt_id for update in updates] == ["attempt-a", "attempt-b"]
    assert all(update.status == "failed" for update in updates)
