"""Real PostgreSQL coverage for the evaluation run matrix."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, text

from framework.database.connection import parse_database_url
from framework.database.migration_models import Conversation, ConversationRun, ExecutionMetric
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import evaluation_run_service
from framework.services.evaluation_run_service import (
    EvaluationCandidateAttemptUpdate,
    EvaluationJudgeAttemptUpdate,
    EvaluationQuestionInput,
    EvaluationQuestionSetInput,
    EvaluationRunService,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def test_evaluation_run_persists_question_model_matrix_and_outcomes(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def _get_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", _get_database)
    owner_user_id = f"auth0|eval-run-{uuid4().hex}"
    run_id: str | None = None
    question_set_id: str | None = None
    conversation_ids: list[str] = []
    metric_ids: list[str] = []

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Evaluation run questions",
                questions=[
                    EvaluationQuestionInput(
                        question="What changed?",
                        expected_answer="The release added evaluations.",
                    ),
                    EvaluationQuestionInput(
                        question="What should we review next?",
                        expected_answer="Review the candidate conversations.",
                    ),
                ],
            ),
        )
        run_id = await EvaluationRunService.create_run(
            owner_user_id=owner_user_id,
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            model_ids=["openai/gpt-5.4-mini", "openai/gpt-5.4"],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
        )
        run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)

        assert run is not None
        assert [question.question for question in run.questions] == [
            "What changed?",
            "What should we review next?",
        ]
        assert [question.expected_answer for question in run.questions] == [
            "The release added evaluations.",
            "Review the candidate conversations.",
        ]
        assert [[attempt.model_id for attempt in question.candidate_attempts] for question in run.questions] == [
            ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
            ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
        ]
        assert all(
            attempt.agent_id == "agent-a" for question in run.questions for attempt in question.candidate_attempts
        )
        assert all(
            len(attempt.judge_attempts) == 1 for question in run.questions for attempt in question.candidate_attempts
        )
        assert all(
            judge_attempt.judge_agent_id == "judge-agent" and judge_attempt.model_id == "openai/gpt-5.4-mini"
            for question in run.questions
            for attempt in question.candidate_attempts
            for judge_attempt in attempt.judge_attempts
        )

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        updates: list[EvaluationCandidateAttemptUpdate] = []
        async with database.async_session_factory() as session:
            for question in run.questions:
                for attempt in question.candidate_attempts:
                    conversation_id = f"conv_{uuid4().hex[:12]}"
                    conversation_ids.append(conversation_id)
                    session.add(
                        Conversation(
                            id=conversation_id,
                            owner_user_id=owner_user_id,
                            title=question.question,
                            extra_metadata={},
                            origin_type="experiment",
                            origin_id=attempt.id,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    call_id = f"call_{uuid4().hex[:12]}"
                    session.add(
                        ConversationRun(
                            id=f"run_{uuid4().hex[:12]}",
                            conversation_id=conversation_id,
                            root_call_id=call_id,
                            user_id=owner_user_id,
                            status="completed",
                        )
                    )
                    metric_id = f"metric_{uuid4().hex[:12]}"
                    metric_ids.append(metric_id)
                    session.add(
                        ExecutionMetric(
                            id=metric_id,
                            call_id=call_id,
                            conversation_id=conversation_id,
                            execution_type="agent",
                            total_tokens=100,
                            input_tokens=60,
                            output_tokens=40,
                            total_cost=0.25 + attempt.candidate_position,
                            llm_calls=1,
                            models_used=[attempt.model_id],
                            duration_ms=1_000 + attempt.candidate_position * 500,
                            success=True,
                            timestamp=now,
                        )
                    )
                    if question.position == 0 and attempt.candidate_position == 0:
                        failed_root_call_id = f"failed_root_{uuid4().hex[:12]}"
                        failed_root_metric_id = f"metric_{uuid4().hex[:12]}"
                        child_metric_id = f"metric_{uuid4().hex[:12]}"
                        metric_ids.extend((failed_root_metric_id, child_metric_id))
                        session.add_all(
                            [
                                ConversationRun(
                                    id=f"run_{uuid4().hex[:12]}",
                                    conversation_id=conversation_id,
                                    root_call_id=failed_root_call_id,
                                    user_id=owner_user_id,
                                    status="failed",
                                ),
                                ExecutionMetric(
                                    id=failed_root_metric_id,
                                    call_id=failed_root_call_id,
                                    conversation_id=conversation_id,
                                    execution_type="agent",
                                    total_tokens=0,
                                    total_cost=0,
                                    llm_calls=0,
                                    duration_ms=9_000,
                                    success=True,
                                    timestamp=now,
                                ),
                                ExecutionMetric(
                                    id=child_metric_id,
                                    call_id=f"child_{uuid4().hex[:12]}",
                                    conversation_id=conversation_id,
                                    execution_type="agent",
                                    total_tokens=0,
                                    total_cost=0,
                                    llm_calls=0,
                                    duration_ms=9_000,
                                    success=True,
                                    timestamp=now,
                                ),
                            ]
                        )
                    judge_conversation_id = f"conv_{uuid4().hex[:12]}"
                    conversation_ids.append(judge_conversation_id)
                    session.add(
                        Conversation(
                            id=judge_conversation_id,
                            owner_user_id=owner_user_id,
                            title="Judge",
                            extra_metadata={},
                            origin_type="experiment",
                            origin_id=attempt.judge_attempts[0].id,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    updates.append(
                        EvaluationCandidateAttemptUpdate(
                            attempt_id=attempt.id,
                            status="completed",
                            conversation_id=conversation_id,
                            judge_attempt_updates=(
                                EvaluationJudgeAttemptUpdate(
                                    judge_attempt_id=attempt.judge_attempts[0].id,
                                    status="completed",
                                    conversation_id=judge_conversation_id,
                                    verdict={
                                        "verdict": "pass",
                                        "reason": "The candidate answer satisfies the expected answer.",
                                    },
                                ),
                            ),
                        )
                    )
            await session.commit()
        with pytest.raises(ValueError):
            await EvaluationRunService.finish_run(
                run_id=run_id,
                owner_user_id=owner_user_id,
                attempt_updates=[
                    EvaluationCandidateAttemptUpdate(
                        attempt_id="attempt-not-in-this-run",
                        status="completed",
                        conversation_id="conversation-not-in-this-run",
                    )
                ],
            )
        await EvaluationRunService.finish_run(
            run_id=run_id,
            owner_user_id=owner_user_id,
            attempt_updates=updates,
        )

        report = await EvaluationRunService.get_report(run_id=run_id, owner_user_id=owner_user_id)
        assert report is not None
        assert [(candidate.model_id, candidate.eligible_attempts) for candidate in report.candidates] == [
            ("openai/gpt-5.4-mini", 2),
            ("openai/gpt-5.4", 2),
        ]
        assert report.candidates[0].cost.value == pytest.approx(0.25)
        assert report.candidates[0].latency.value == pytest.approx(1.0)
        assert report.candidates[1].cost.value == pytest.approx(1.25)
        assert report.candidates[1].tokens.value == pytest.approx(100)

        completed = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert completed is not None
        assert completed.status == "completed"
        assert all(
            attempt.status == "completed" for question in completed.questions for attempt in question.candidate_attempts
        )
        assert all(
            attempt.conversation_id for question in completed.questions for attempt in question.candidate_attempts
        )
        assert all(
            judge_attempt.status == "completed"
            and judge_attempt.verdict["verdict"] == "pass"
            and isinstance(judge_attempt.verdict["reason"], str)
            for question in completed.questions
            for attempt in question.candidate_attempts
            for judge_attempt in attempt.judge_attempts
        )
        assert completed.updated_at >= completed.created_at
    finally:
        if run_id is not None:
            async with database.async_session_factory() as session:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
                if conversation_ids:
                    await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
                if metric_ids:
                    await session.execute(delete(ExecutionMetric).where(ExecutionMetric.id.in_(metric_ids)))
                if question_set_id is not None:
                    await session.execute(
                        text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                        {"question_set_id": question_set_id},
                    )
                await session.commit()
        await database.close()


async def test_evaluation_run_fails_when_a_required_judge_fails(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def _get_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", _get_database)
    owner_user_id = f"auth0|eval-judge-failure-{uuid4().hex}"
    run_id: str | None = None
    question_set_id: str | None = None

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Judge failure questions",
                questions=[EvaluationQuestionInput(question="What changed?", expected_answer="The release changed.")],
            ),
        )
        run_id = await EvaluationRunService.create_run(
            owner_user_id=owner_user_id,
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            model_ids=["openai/gpt-5.4-mini"],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
        )
        run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert run is not None
        attempt = run.questions[0].candidate_attempts[0]
        judge_attempt = attempt.judge_attempts[0]

        with pytest.raises(ValueError):
            await EvaluationRunService.finish_run(
                run_id=run_id,
                owner_user_id=owner_user_id,
                attempt_updates=[
                    EvaluationCandidateAttemptUpdate(
                        attempt_id=attempt.id,
                        status="completed",
                        conversation_id=f"candidate-{uuid4().hex}",
                        judge_attempt_updates=(
                            EvaluationJudgeAttemptUpdate(
                                judge_attempt_id=judge_attempt.id,
                                status="completed",
                                conversation_id=f"judge-{uuid4().hex}",
                            ),
                        ),
                    )
                ],
            )

        await EvaluationRunService.finish_run(
            run_id=run_id,
            owner_user_id=owner_user_id,
            attempt_updates=[
                EvaluationCandidateAttemptUpdate(
                    attempt_id=attempt.id,
                    status="completed",
                    judge_attempt_updates=(
                        EvaluationJudgeAttemptUpdate(
                            judge_attempt_id=judge_attempt.id,
                            status="failed",
                            error="Judge execution failed",
                        ),
                    ),
                )
            ],
        )

        failed = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert failed is not None
        assert failed.status == "failed"
        assert failed.questions[0].candidate_attempts[0].status == "completed"
        assert failed.questions[0].candidate_attempts[0].judge_attempts[0].status == "failed"
    finally:
        if run_id is not None:
            async with database.async_session_factory() as session:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
                if question_set_id is not None:
                    await session.execute(
                        text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                        {"question_set_id": question_set_id},
                    )
                await session.commit()
        await database.close()


async def test_evaluation_run_rejects_judge_updates_attached_to_the_wrong_candidate(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def _get_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", _get_database)
    owner_user_id = f"auth0|eval-judge-owner-{uuid4().hex}"
    run_id: str | None = None
    question_set_id: str | None = None

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Judge ownership questions",
                questions=[EvaluationQuestionInput(question="What changed?", expected_answer="The release changed.")],
            ),
        )
        run_id = await EvaluationRunService.create_run(
            owner_user_id=owner_user_id,
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            model_ids=["openai/gpt-5.4-mini", "openai/gpt-5.4"],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
        )
        run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert run is not None
        attempts = run.questions[0].candidate_attempts
        first_judge = attempts[0].judge_attempts[0]
        second_judge = attempts[1].judge_attempts[0]

        with pytest.raises(ValueError):
            await EvaluationRunService.finish_run(
                run_id=run_id,
                owner_user_id=owner_user_id,
                attempt_updates=[
                    EvaluationCandidateAttemptUpdate(
                        attempt_id=attempts[0].id,
                        status="completed",
                        conversation_id=f"candidate-{uuid4().hex}",
                        judge_attempt_updates=(
                            EvaluationJudgeAttemptUpdate(
                                judge_attempt_id=second_judge.id,
                                status="completed",
                                conversation_id=f"judge-{uuid4().hex}",
                                verdict={"verdict": "pass", "reason": "The answer is correct."},
                            ),
                        ),
                    ),
                    EvaluationCandidateAttemptUpdate(
                        attempt_id=attempts[1].id,
                        status="completed",
                        conversation_id=f"candidate-{uuid4().hex}",
                        judge_attempt_updates=(
                            EvaluationJudgeAttemptUpdate(
                                judge_attempt_id=first_judge.id,
                                status="completed",
                                conversation_id=f"judge-{uuid4().hex}",
                                verdict={"verdict": "pass", "reason": "The answer is correct."},
                            ),
                        ),
                    ),
                ],
            )
    finally:
        if run_id is not None:
            async with database.async_session_factory() as session:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
                if question_set_id is not None:
                    await session.execute(
                        text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                        {"question_set_id": question_set_id},
                    )
                await session.commit()
        await database.close()
