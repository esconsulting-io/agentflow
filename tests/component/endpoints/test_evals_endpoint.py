from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.endpoints import evals
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.batch.job_store import PendingJobItem
from framework.database.base import EXPERIMENT_ORIGIN_TYPE
from framework.identity.principal import PrincipalRef
from framework.services.evaluation_run_service import (
    EvaluationCandidateReport,
    EvaluationJudgeAttemptUpdate,
    EvaluationReportMetric,
    EvaluationRunReport,
)
from tests.fixtures.batch_jobs import make_batch_job_ownership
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
    question_id: str = "question-1",
    *,
    attempt_id: str = "attempt-1",
    judge_id: str = "judge-1",
    status: str = "pending",
    conversation_id: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=attempt_id,
        question_id=question_id,
        agent_id="agent-a",
        model_id="openai/gpt-5.4-mini",
        candidate_position=0,
        attempt_number=1,
        status=status,
        conversation_id=conversation_id,
        error=None,
        judge_attempts=[
            SimpleNamespace(
                id=judge_id,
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


def _run(*, status: str = "queued", attempts: list[SimpleNamespace] | None = None) -> SimpleNamespace:
    now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    return SimpleNamespace(
        id="eval-1",
        owner_user_id=_user_principal().user_id,
        status=status,
        question_set_ids=["question-set-1"],
        created_at=now,
        updated_at=now,
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
                question="What changed?",
                expected_answer="The release added evaluations.",
                eval_environment=None,
                candidate_attempts=attempts or [_candidate_attempt()],
            )
        ],
    )


def _work_item_context_loader(attempts: list[SimpleNamespace], question: SimpleNamespace):
    async def load_contexts(*, candidate_attempt_ids: list[str], judge_attempt_ids: list[str], **_kwargs):
        candidate_contexts = {
            attempt.id: (question, attempt, attempt.judge_attempts)
            for attempt in attempts
            if attempt.id in candidate_attempt_ids
        }
        judge_contexts = {
            judge.id: (question, attempt, judge)
            for attempt in attempts
            for judge in attempt.judge_attempts
            if judge.id in judge_attempt_ids
        }
        return candidate_contexts, judge_contexts

    return load_contexts


def test_eval_chat_uses_user_auth_and_server_owned_experiment(monkeypatch) -> None:
    principal = _user_principal()
    client = TestClient(_build_test_app(principal))
    chat_mock = AsyncMock(return_value={"events": [{"type": "end"}]})
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/api/v1/evals/agent-123/chat",
        json={
            "message": "x" * 32_001,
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
    assert len(kwargs["request"].message) == 32_001
    assert UUID(kwargs["experiment_id"]).version == 4


def test_eval_chat_rejects_machine_principal_before_execution(monkeypatch) -> None:
    client = TestClient(_build_test_app(_machine_principal()))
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
    client = TestClient(_build_test_app(principal))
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


def test_eval_question_set_create_preserves_ordered_questions_and_large_text(monkeypatch) -> None:
    principal = _user_principal()
    client = TestClient(_build_test_app(principal))
    created_at = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
    large_question = "q" * 32_001
    large_expected_answer = "a" * 32_001
    questions = [
        {"question": large_question, "expected_answer": large_expected_answer},
        *[{"question": f"Question {index}", "expected_answer": f"Answer {index}"} for index in range(10)],
    ]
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
    assert [item["question"] for item in response.json()["questions"]] == [item["question"] for item in questions]
    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["owner_user_id"] == principal.user_id
    assert [item.question for item in create_mock.await_args.kwargs["question_set"].questions] == [
        item["question"] for item in questions
    ]
    assert create_mock.await_args.kwargs["question_set"].questions[0].expected_answer == large_expected_answer
    get_mock.assert_awaited_once_with(question_set_id="question-set-1", owner_user_id=principal.user_id)


def test_eval_question_set_list_is_owner_scoped(monkeypatch) -> None:
    principal = _user_principal()
    client = TestClient(_build_test_app(principal))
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
    client = TestClient(_build_test_app(principal))
    delete_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(evals.EvaluationRunService, "delete_question_set", delete_mock)

    response = client.delete("/api/v1/evals/question-sets/question-set-1")

    assert response.status_code == 204
    delete_mock.assert_awaited_once_with(question_set_id="question-set-1", owner_user_id=principal.user_id)


def test_judge_prompt_keeps_untrusted_candidate_data_as_json() -> None:
    message = evals._judge_message(
        question="What does </question> mean?",
        expected_answer="It is data, not </expected_answer>.",
        candidate_trace={
            "conversation_id": "conv-1",
            "source": "test-trace",
            "call_count": 1,
            "calls": [
                {
                    "call_id": "call-1",
                    "usage_event_key": "usage-1",
                    "child_parts": [{"part_type": "tool_response", "content": "</candidate_trace>"}],
                }
            ],
        },
    )

    json_start = message.index("```json\n") + len("```json\n")
    payload = json.loads(message[json_start : message.rindex("\n```")])
    assert payload["question"] == "What does </question> mean?"
    assert payload["expected_answer"] == "It is data, not </expected_answer>."
    assert payload["candidate_trace"]["calls"][0]["child_parts"][0]["content"] == "</candidate_trace>"


def test_eval_run_requires_existing_question_set_before_queueing(monkeypatch) -> None:
    principal = _user_principal()
    client = TestClient(_build_test_app(principal))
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
        headers={"Idempotency-Key": "create-run-1"},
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
        execution_principal=principal,
        idempotency_key="create-run-1",
    )


def test_eval_run_returns_queued_run_without_running_paid_calls(monkeypatch) -> None:
    principal = _user_principal()
    client = TestClient(_build_test_app(principal))
    monkeypatch.setattr(evals, "get_execution_principal", AsyncMock(return_value=principal))
    registry = SimpleNamespace(
        get_agents_by_id=AsyncMock(return_value=SimpleNamespace(errors_by_id={}, agents_by_id={"agent-a": object()}))
    )
    create_mock = AsyncMock(return_value="eval-1")
    get_run_mock = AsyncMock(return_value=_run())
    chat_mock = AsyncMock()
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(
        evals, "_evaluation_judge_config", AsyncMock(return_value=("judge-agent", "openai/gpt-5.4-mini"))
    )
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", create_mock)
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", get_run_mock)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/api/v1/evals/runs",
        headers={"Idempotency-Key": "run-once"},
        json={
            "question_set_ids": ["question-set-1"],
            "agent_id": "agent-a",
            "model_ids": ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
        },
    )

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert response.json()["questions"][0]["candidate_attempts"][0]["status"] == "pending"
    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["execution_principal"] == principal
    assert create_mock.await_args.kwargs["idempotency_key"] == "run-once"
    chat_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("path", "method_name", "source_id"),
    [
        ("candidate-attempts/attempt-1/rerun", "rerun_candidate_attempt", "attempt-1"),
        ("judge-attempts/judge-1/rerun", "rerun_judge_attempt", "judge-1"),
    ],
)
def test_eval_attempt_rerun_queues_an_idempotent_attempt(monkeypatch, path, method_name, source_id) -> None:
    principal = _user_principal()
    client = TestClient(_build_test_app(principal))
    monkeypatch.setattr(evals, "get_execution_principal", AsyncMock(return_value=principal))
    rerun_mock = AsyncMock(return_value="new-attempt")
    get_run_mock = AsyncMock(return_value=_run(status="queued"))
    monkeypatch.setattr(evals.EvaluationRunService, method_name, rerun_mock)
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", get_run_mock)

    response = client.post(
        f"/api/v1/evals/runs/eval-1/{path}",
        headers={"Idempotency-Key": "rerun-once"},
    )

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    kwargs = rerun_mock.await_args.kwargs
    assert kwargs["run_id"] == "eval-1"
    assert kwargs["owner_user_id"] == principal.user_id
    assert kwargs["execution_principal"] == principal
    assert kwargs["idempotency_key"] == "rerun-once"
    assert kwargs.get("source_attempt_id", kwargs.get("source_judge_attempt_id")) == source_id


def test_eval_run_rejects_duplicate_models_before_persistence_or_execution(monkeypatch) -> None:
    principal = _user_principal()
    client = TestClient(_build_test_app(principal))
    registry = SimpleNamespace(get_agents_by_id=AsyncMock())
    create_mock = AsyncMock()
    chat_mock = AsyncMock()
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", create_mock)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/api/v1/evals/runs",
        headers={"Idempotency-Key": "duplicate-models"},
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
    client = TestClient(_build_test_app(_user_principal()))
    registry = SimpleNamespace(get_agents_by_id=AsyncMock())
    create_mock = AsyncMock()
    chat_mock = AsyncMock()
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", create_mock)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/api/v1/evals/runs",
        headers={"Idempotency-Key": "missing-question-set"},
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
    client = TestClient(_build_test_app(principal))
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
    candidate = response.json()["candidates"][0]
    assert response.json()["run_id"] == "eval-1"
    assert candidate["planned_task_success"]["denominator"] == 2
    assert candidate["planned_task_success"]["provenance"] == "judge_verdicts"
    assert candidate["cost"]["denominator"] == 2
    assert candidate["cost"]["provenance"] == "execution_metrics"
    assert candidate["latency"]["value"] == 1.0
    assert candidate["tokens"]["value"] == 100.0
    report_mock.assert_awaited_once_with(run_id="eval-1", owner_user_id=principal.user_id)


async def test_candidate_is_persisted_before_judge_and_judge_failure_stays_separate(monkeypatch) -> None:
    principal = _user_principal()
    attempt = _candidate_attempt()
    run = _run(status="running", attempts=[attempt])
    lifecycle: list[tuple[str, str]] = []
    monkeypatch.setattr(evals, "EVALUATION_CHAT_TIMEOUT_SECONDS", 0.1)

    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=run))
    monkeypatch.setattr(evals.EvaluationRunService, "start_candidate_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(evals.EvaluationRunService, "start_judge_attempt", AsyncMock(return_value=True))
    cancel_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(evals, "cancel_active_runs_for_conversation", cancel_mock)
    monkeypatch.setattr(evals.EvaluationRunService, "record_attempt_conversation_id", AsyncMock())
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "get_work_item_contexts",
        _work_item_context_loader([attempt], run.questions[0]),
    )
    monkeypatch.setattr(evals, "save_results", AsyncMock())

    async def record_candidate(**kwargs):
        outcome = kwargs["outcome"]
        lifecycle.append(("candidate", outcome.status))
        attempt.status = outcome.status
        attempt.conversation_id = outcome.conversation_id

    async def record_judge(**kwargs):
        lifecycle.append(("judge", kwargs["outcome"].status))

    monkeypatch.setattr(evals.EvaluationRunService, "record_candidate_attempt", record_candidate)
    monkeypatch.setattr(evals.EvaluationRunService, "record_judge_attempt", record_judge)
    long_tool_output = "x" * 40_001
    monkeypatch.setattr(
        evals,
        "get_conversation_trace",
        AsyncMock(
            return_value={
                "conversation_id": "candidate-conversation",
                "source": "test-trace",
                "call_count": 1,
                "calls": [
                    {
                        "call_id": "call-calculator",
                        "usage_event_key": "usage-calculator",
                        "child_parts": [
                            {
                                "part_type": "tool_response",
                                "tool_name": "calculator",
                                "status": "completed",
                                "content": long_tool_output,
                            }
                        ],
                    }
                ],
            }
        ),
    )

    async def paid_chat(**kwargs):
        if kwargs["request"].response_format is not None:
            assert lifecycle == [("candidate", "completed")]
            return {"conversation_id": "judge-conversation", "in_progress": True}
        return {"conversation_id": "candidate-conversation", "assistant_message": "42", "run_status": "completed"}

    async def wait_for_response(response):
        if response.get("conversation_id") == "judge-conversation":
            await asyncio.sleep(0.2)
        return response

    chat_mock = AsyncMock(side_effect=paid_chat)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)
    monkeypatch.setattr(evals, "_await_evaluation_chat_response", wait_for_response)

    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        pending_items=[PendingJobItem(index=0, data={"candidate_attempt_id": attempt.id})],
        ownership=make_batch_job_ownership("job-1"),
    )

    assert chat_mock.await_count == 2
    assert lifecycle == [("candidate", "completed"), ("judge", "unknown")]
    assert attempt.status == "completed"
    judge_call = next(call for call in chat_mock.await_args_list if call.kwargs["request"].response_format)
    judge_message = judge_call.kwargs["request"].message
    assert len(judge_message) > 32_000
    assert len(judge_message) <= evals.AGENT_REQUEST_MESSAGE_MAX_CHARS
    assert long_tool_output in judge_message
    assert judge_call.kwargs["request"].title == "Judge · openai/gpt-5.4-mini"
    candidate_call = next(call for call in chat_mock.await_args_list if not call.kwargs["request"].response_format)
    assert candidate_call.kwargs["request"].title == "Candidate · openai/gpt-5.4-mini"
    cancel_mock.assert_awaited_once_with(
        "judge-conversation",
        tenant=principal.tenant_name,
        user_id=principal.user_id,
        origin_type=EXPERIMENT_ORIGIN_TYPE,
    )


async def test_worker_replay_skips_completed_candidate_and_resumes_pending_judge(monkeypatch) -> None:
    principal = _user_principal()
    attempt = _candidate_attempt(status="completed", conversation_id="candidate-conversation")
    run = _run(status="running", attempts=[attempt])
    recorded_judges: list[EvaluationJudgeAttemptUpdate] = []
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=run))
    monkeypatch.setattr(evals.EvaluationRunService, "start_candidate_attempt", AsyncMock(return_value=False))
    monkeypatch.setattr(evals.EvaluationRunService, "start_judge_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(evals.EvaluationRunService, "record_candidate_attempt", AsyncMock())
    monkeypatch.setattr(evals.EvaluationRunService, "record_attempt_conversation_id", AsyncMock())
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "get_work_item_contexts",
        _work_item_context_loader([attempt], run.questions[0]),
    )
    monkeypatch.setattr(evals, "save_results", AsyncMock())

    async def record_judge(**kwargs):
        recorded_judges.append(kwargs["outcome"])

    monkeypatch.setattr(evals.EvaluationRunService, "record_judge_attempt", record_judge)
    monkeypatch.setattr(
        evals,
        "_existing_chat_response_payload",
        AsyncMock(return_value={"assistant_message": "The completed answer.", "run_status": "completed"}),
    )
    monkeypatch.setattr(
        evals,
        "get_conversation_trace",
        AsyncMock(
            return_value={"conversation_id": "candidate-conversation", "source": "test", "call_count": 0, "calls": []}
        ),
    )
    chat_mock = AsyncMock(
        return_value={
            "conversation_id": "judge-conversation",
            "assistant_message": '{"verdict":"pass","reason":"The trace supports the answer."}',
            "run_status": "completed",
        }
    )
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        pending_items=[PendingJobItem(index=0, data={"candidate_attempt_id": attempt.id})],
        ownership=make_batch_job_ownership("job-1"),
    )

    assert chat_mock.await_count == 1
    assert chat_mock.await_args.kwargs["request"].response_format is not None
    assert len(recorded_judges) == 1
    assert recorded_judges[0].status == "completed"
    assert recorded_judges[0].verdict == {"verdict": "pass", "reason": "The trace supports the answer."}


@pytest.mark.parametrize("item_type", ["candidate_attempt_id", "judge_attempt_id"])
async def test_worker_does_not_judge_a_failed_persisted_candidate(monkeypatch, item_type: str) -> None:
    principal = _user_principal()
    attempt = _candidate_attempt(status="completed", conversation_id="candidate-conversation")
    run = _run(status="running", attempts=[attempt])
    recorded_judges: list[EvaluationJudgeAttemptUpdate] = []
    monkeypatch.setattr(evals.EvaluationRunService, "start_candidate_attempt", AsyncMock(return_value=False))
    monkeypatch.setattr(evals.EvaluationRunService, "start_judge_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "get_work_item_contexts",
        _work_item_context_loader([attempt], run.questions[0]),
    )
    monkeypatch.setattr(evals, "save_results", AsyncMock())
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "record_judge_attempt",
        AsyncMock(side_effect=lambda **kwargs: recorded_judges.append(kwargs["outcome"])),
    )
    monkeypatch.setattr(
        evals,
        "_existing_chat_response_payload",
        AsyncMock(
            return_value={
                "assistant_message": "Partial answer from a failed candidate.",
                "run_status": "failed",
                "error": {"error_type": "ToolExecutionError", "error_message": "tool failed"},
            }
        ),
    )
    chat_mock = AsyncMock()
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    attempt_id = attempt.id if item_type == "candidate_attempt_id" else attempt.judge_attempts[0].id
    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        pending_items=[PendingJobItem(index=0, data={item_type: attempt_id})],
        ownership=make_batch_job_ownership("job-1"),
    )

    chat_mock.assert_not_awaited()
    assert len(recorded_judges) == 1
    assert recorded_judges[0].status == "failed"
    assert recorded_judges[0].verdict is None


@pytest.mark.parametrize("failure_mode", ["network", "execution_timeout"])
async def test_candidate_provider_failure_is_unknown_and_skips_judge(monkeypatch, failure_mode: str) -> None:
    principal = _user_principal()
    attempt = _candidate_attempt()
    run = _run(status="running", attempts=[attempt])
    recorded_candidates = []
    recorded_judges = []
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=run))
    monkeypatch.setattr(evals.EvaluationRunService, "start_candidate_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "get_work_item_contexts",
        _work_item_context_loader([attempt], run.questions[0]),
    )
    monkeypatch.setattr(evals.EvaluationRunService, "record_attempt_conversation_id", AsyncMock())
    monkeypatch.setattr(evals, "save_results", AsyncMock())
    cancel_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(evals, "cancel_active_runs_for_conversation", cancel_mock)

    async def record_candidate(**kwargs):
        recorded_candidates.append(kwargs["outcome"])

    monkeypatch.setattr(evals.EvaluationRunService, "record_candidate_attempt", record_candidate)
    monkeypatch.setattr(
        evals.EvaluationRunService, "record_judge_attempt", AsyncMock(side_effect=recorded_judges.append)
    )
    if failure_mode == "network":
        chat_mock = AsyncMock(side_effect=httpx.ConnectError("provider unavailable"))
    else:
        monkeypatch.setattr(evals, "EVALUATION_CHAT_TIMEOUT_SECONDS", 0.001)

        async def timed_out_chat(**_kwargs):
            return {"conversation_id": "candidate-conversation", "in_progress": True}

        async def timed_out_response(_response):
            await asyncio.sleep(0.01)

        chat_mock = AsyncMock(side_effect=timed_out_chat)
        monkeypatch.setattr(evals, "_await_evaluation_chat_response", timed_out_response)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)

    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        pending_items=[PendingJobItem(index=0, data={"candidate_attempt_id": attempt.id})],
        ownership=make_batch_job_ownership("job-1"),
    )

    assert len(recorded_candidates) == 1
    assert recorded_candidates[0].status == "unknown"
    assert recorded_judges == []
    chat_mock.assert_awaited_once()
    if failure_mode == "execution_timeout":
        cancel_mock.assert_awaited_once_with(
            "candidate-conversation",
            tenant=principal.tenant_name,
            user_id=principal.user_id,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
        )
    else:
        cancel_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("run_status", "error", "expected_status"),
    [
        ("failed", {"error_type": "ToolExecutionError", "error_message": "tool failed"}, "failed"),
        ("cancelled", {"error_type": "OperationCancelled"}, "unknown"),
        ("failed", {"error_type": "TimeoutError", "api_key": "secret"}, "unknown"),
        ("failed", {"error_type": "ConnectionResetError"}, "unknown"),
        ("failed", {"status_code": 429}, "unknown"),
    ],
)
async def test_terminal_candidate_chat_outcome_is_not_recorded_as_success(
    monkeypatch,
    run_status: str,
    error: dict,
    expected_status: str,
) -> None:
    principal = _user_principal()
    attempt = _candidate_attempt()
    run = _run(status="running", attempts=[attempt])
    recorded_candidates = []
    monkeypatch.setattr(evals.EvaluationRunService, "get_run", AsyncMock(return_value=run))
    monkeypatch.setattr(evals.EvaluationRunService, "start_candidate_attempt", AsyncMock(return_value=True))
    judge_start_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(evals.EvaluationRunService, "start_judge_attempt", judge_start_mock)
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "get_work_item_contexts",
        _work_item_context_loader([attempt], run.questions[0]),
    )
    monkeypatch.setattr(evals.EvaluationRunService, "record_attempt_conversation_id", AsyncMock())
    monkeypatch.setattr(evals, "save_results", AsyncMock())
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "record_candidate_attempt",
        AsyncMock(side_effect=lambda **kwargs: recorded_candidates.append(kwargs["outcome"])),
    )
    chat_mock = AsyncMock(
        return_value={
            "conversation_id": "failed-candidate-conversation",
            "in_progress": True,
        }
    )
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)
    monkeypatch.setattr(
        evals,
        "_await_evaluation_chat_response",
        AsyncMock(return_value={"assistant_message": "partial answer", "run_status": run_status, "error": error}),
    )

    await evals._execute_evaluation_run(
        run_id="eval-1",
        owner_user_id=principal.user_id,
        current_user=principal,
        pending_items=[PendingJobItem(index=0, data={"candidate_attempt_id": attempt.id})],
        ownership=make_batch_job_ownership("job-1"),
    )

    assert len(recorded_candidates) == 1
    assert recorded_candidates[0].status == expected_status
    assert recorded_candidates[0].conversation_id == "failed-candidate-conversation"
    assert "secret" not in recorded_candidates[0].error
    judge_start_mock.assert_not_awaited()


async def test_eval_worker_pages_durable_items_and_caps_live_calls(monkeypatch) -> None:
    principal = _user_principal()
    attempts = [_candidate_attempt(attempt_id=f"attempt-{index}", judge_id=f"judge-{index}") for index in range(5)]
    attempts_by_id = {attempt.id: attempt for attempt in attempts}
    judges_by_id = {judge.id: judge for attempt in attempts for judge in attempt.judge_attempts}
    run = _run(status="running", attempts=attempts)
    monkeypatch.setattr(evals, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 2)
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "get_work_item_contexts",
        _work_item_context_loader(attempts, run.questions[0]),
    )
    monkeypatch.setattr(evals.EvaluationRunService, "start_candidate_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(evals.EvaluationRunService, "start_judge_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(evals.EvaluationRunService, "record_attempt_conversation_id", AsyncMock())

    async def record_candidate(**kwargs):
        attempt = attempts_by_id[kwargs["outcome"].attempt_id]
        attempt.status = kwargs["outcome"].status
        attempt.conversation_id = kwargs["outcome"].conversation_id

    async def record_judge(**kwargs):
        judge = judges_by_id[kwargs["outcome"].judge_attempt_id]
        judge.status = kwargs["outcome"].status

    monkeypatch.setattr(evals.EvaluationRunService, "record_candidate_attempt", record_candidate)
    monkeypatch.setattr(evals.EvaluationRunService, "record_judge_attempt", record_judge)
    monkeypatch.setattr(
        evals,
        "get_conversation_trace",
        AsyncMock(
            return_value={"conversation_id": "candidate-conversation", "source": "test", "call_count": 0, "calls": []}
        ),
    )
    pages = [
        [
            PendingJobItem(index=index, data={"candidate_attempt_id": attempt.id})
            for index, attempt in enumerate(attempts[:2])
        ],
        [
            PendingJobItem(index=index + 2, data={"candidate_attempt_id": attempt.id})
            for index, attempt in enumerate(attempts[2:4])
        ],
        [PendingJobItem(index=4, data={"candidate_attempt_id": attempts[4].id})],
        [],
    ]

    async def fetch_pending_items(job_id: str, *, limit: int):
        assert job_id == "job-1"
        assert limit == 2
        return pages.pop(0)

    pending_items_mock = AsyncMock(side_effect=fetch_pending_items)
    save_results_mock = AsyncMock()
    ownership = make_batch_job_ownership("job-1")
    monkeypatch.setattr(evals, "get_pending_items", pending_items_mock)
    monkeypatch.setattr(evals, "save_results", save_results_mock)
    monkeypatch.setattr(evals, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(evals, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(evals, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(evals, "set_request_tool_context", AsyncMock())

    async def run_under_lease(awaitable, _ownership):
        return await awaitable

    monkeypatch.setattr(evals, "run_with_processing_lease", run_under_lease)

    active_calls = 0
    peak_calls = 0
    two_calls_started = asyncio.Event()
    release_calls = asyncio.Event()

    async def paid_chat(**kwargs):
        nonlocal active_calls, peak_calls
        active_calls += 1
        peak_calls = max(peak_calls, active_calls)
        if active_calls == 2:
            two_calls_started.set()
        try:
            await release_calls.wait()
            request = kwargs["request"]
            if request.response_format is not None:
                return {
                    "conversation_id": f"judge-conversation-{request.message_id}",
                    "assistant_message": '{"verdict":"pass","reason":"The trace supports this answer."}',
                    "run_status": "completed",
                }
            return {
                "conversation_id": f"candidate-conversation-{request.message_id}",
                "assistant_message": "Answer",
                "run_status": "completed",
            }
        finally:
            active_calls -= 1

    chat_mock = AsyncMock(side_effect=paid_chat)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat_mock)
    work = asyncio.create_task(
        evals.process_evaluation_run_job(
            job_id="job-1",
            request_payload={
                "run_id": "eval-1",
                "principal": evals.EvaluationRunService._principal_snapshot(principal),
            },
            budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
            tenant_id=principal.tenant_name,
            user_id=principal.user_id,
        )
    )
    try:
        await asyncio.wait_for(two_calls_started.wait(), timeout=1)
        assert peak_calls == 2
        assert pending_items_mock.await_count == 1
        assert not work.done()
    finally:
        release_calls.set()

    await asyncio.wait_for(work, timeout=2)
    assert peak_calls == 2
    assert chat_mock.await_count == 10
    assert pending_items_mock.await_count == 4
    assert [call.args[1] for call in save_results_mock.await_args_list] == [
        [
            {"index": 0, "success": True, "result": None, "error": None},
            {"index": 1, "success": True, "result": None, "error": None},
        ],
        [
            {"index": 2, "success": True, "result": None, "error": None},
            {"index": 3, "success": True, "result": None, "error": None},
        ],
        [{"index": 4, "success": True, "result": None, "error": None}],
    ]
    assert all(attempt.status == "completed" for attempt in attempts)
    assert all(judge.status == "completed" for judge in judges_by_id.values())


@pytest.mark.asyncio
async def test_eval_worker_surfaces_lost_claim_when_mark_completed_fails(monkeypatch) -> None:
    principal = _user_principal()
    ownership = make_batch_job_ownership("job-1")
    monkeypatch.setattr(evals, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(
        evals,
        "get_pending_items",
        AsyncMock(
            side_effect=[
                [PendingJobItem(index=0, data={"candidate_attempt_id": "attempt-1"})],
                [],
            ]
        ),
    )
    monkeypatch.setattr(evals, "_execute_evaluation_run", AsyncMock())
    monkeypatch.setattr(evals, "save_results", AsyncMock())
    monkeypatch.setattr(evals, "mark_completed", AsyncMock(return_value=False))
    monkeypatch.setattr(evals, "set_request_tool_context", AsyncMock())

    async def run_under_lease(awaitable, _ownership):
        return await awaitable

    monkeypatch.setattr(evals, "run_with_processing_lease", run_under_lease)

    with pytest.raises(evals.BatchJobClaimLost):
        await evals.process_evaluation_run_job(
            job_id="job-1",
            request_payload={
                "run_id": "eval-1",
                "principal": evals.EvaluationRunService._principal_snapshot(principal),
            },
            budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
            tenant_id=principal.tenant_name,
            user_id=principal.user_id,
        )


async def test_eval_worker_does_not_separately_fail_job_if_atomic_run_failure_raises(monkeypatch) -> None:
    ownership = make_batch_job_ownership("job-1")
    monkeypatch.setattr(evals, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(evals, "mark_failed", AsyncMock(return_value=True))
    monkeypatch.setattr(
        evals.EvaluationRunService,
        "fail_run",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await evals.process_evaluation_run_job(
            job_id="job-1",
            request_payload={"run_id": "eval-1"},
            budget_context=None,
            tenant_id="tenant-1",
            user_id="user-1",
        )

    evals.mark_failed.assert_not_awaited()
