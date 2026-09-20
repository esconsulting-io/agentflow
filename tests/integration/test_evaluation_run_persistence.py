"""Real PostgreSQL coverage for the evaluation run matrix."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, text

from framework.database.connection import parse_database_url
from framework.database.migration_models import Conversation
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import evaluation_run_service
from framework.services.evaluation_run_service import (
    EvaluationCandidateAttemptUpdate,
    EvaluationQuestionInput,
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
    conversation_ids: list[str] = []

    try:
        run_id = await EvaluationRunService.create_run(
            owner_user_id=owner_user_id,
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
            agent_id="agent-a",
            model_ids=["openai/gpt-5.4-mini", "openai/gpt-5.4"],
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
                    updates.append(
                        EvaluationCandidateAttemptUpdate(
                            attempt_id=attempt.id,
                            status="completed",
                            conversation_id=conversation_id,
                        )
                    )
            await session.commit()
        with pytest.raises(ValueError, match="must match the run's attempts exactly"):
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

        completed = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert completed is not None
        assert completed.status == "completed"
        assert all(
            attempt.status == "completed" for question in completed.questions for attempt in question.candidate_attempts
        )
        assert all(
            attempt.conversation_id for question in completed.questions for attempt in question.candidate_attempts
        )
        assert completed.updated_at >= completed.created_at
    finally:
        if run_id is not None:
            async with database.async_session_factory() as session:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
                if conversation_ids:
                    await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
                await session.commit()
        await database.close()
