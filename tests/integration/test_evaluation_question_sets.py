"""Real PostgreSQL coverage for reusable evaluation question sets."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import text

from framework.database.connection import parse_database_url
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import evaluation_run_service
from framework.services.evaluation_run_service import (
    EvaluationQuestionInput,
    EvaluationQuestionSetInput,
    EvaluationQuestionSetNotFoundError,
    EvaluationRunService,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def test_question_set_is_owner_scoped_and_run_questions_are_snapshotted(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def _get_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", _get_database)
    owner_user_id = canonical_test_user_id(f"eval-question-set-{uuid4().hex}")
    other_user_id = canonical_test_user_id(f"eval-question-set-other-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=f"eval-question-set-{uuid4().hex}")
    question_set_ids: list[str] = []
    run_id: str | None = None

    try:
        questions = [
            EvaluationQuestionInput(
                question=f"Question {index}",
                expected_answer=f"Expected answer {index}.",
            )
            for index in range(11)
        ]
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Launch review",
                eval_environment="demo",
                questions=questions,
            ),
        )
        question_set_ids.append(question_set_id)
        second_question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Safety review",
                eval_environment="core",
                questions=[EvaluationQuestionInput(question="Safe?", expected_answer="Yes.")],
            ),
        )
        question_set_ids.append(second_question_set_id)
        other_question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=other_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Other user's set",
                questions=[EvaluationQuestionInput(question="Private?", expected_answer="Yes.")],
            ),
        )
        question_set_ids.append(other_question_set_id)

        question_set = await EvaluationRunService.get_question_set(
            question_set_id=question_set_id,
            owner_user_id=owner_user_id,
        )
        assert question_set is not None
        assert [item.question for item in question_set.questions] == [item.question for item in questions]
        assert (
            await EvaluationRunService.get_question_set(
                question_set_id=other_question_set_id,
                owner_user_id=owner_user_id,
            )
            is None
        )

        owner_sets, total = await EvaluationRunService.list_question_sets(
            owner_user_id=owner_user_id,
            limit=50,
            offset=0,
        )
        assert total == 2
        assert {item.id for item in owner_sets} == {question_set_id, second_question_set_id}

        run_id = await EvaluationRunService.create_run(
            owner_user_id=owner_user_id,
            question_set_ids=[question_set_id, second_question_set_id],
            agent_id="agent-a",
            model_ids=["openai/gpt-5.4-mini", "openai/gpt-5.4"],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
            execution_principal=principal,
            idempotency_key="question-set-snapshot-run",
        )

        replaced = await EvaluationRunService.replace_question_set(
            owner_user_id=owner_user_id,
            question_set_id=question_set_id,
            question_set=EvaluationQuestionSetInput(
                name="Launch review v2",
                questions=[
                    EvaluationQuestionInput(
                        question="What is next?",
                        expected_answer="Review the candidate conversations first.",
                    )
                ],
            ),
        )
        assert replaced is True

        updated_set = await EvaluationRunService.get_question_set(
            question_set_id=question_set_id,
            owner_user_id=owner_user_id,
        )
        assert updated_set is not None
        assert updated_set.name == "Launch review v2"
        assert [item.expected_answer for item in updated_set.questions] == ["Review the candidate conversations first."]

        run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert run is not None
        assert run.question_set_ids == [question_set_id, second_question_set_id]
        assert [item.question for item in run.questions] == [item.question for item in questions] + ["Safe?"]
        assert [item.eval_environment for item in run.questions] == ["demo"] * len(questions) + ["core"]
        assert [item.expected_answer for item in run.questions] == [item.expected_answer for item in questions] + [
            "Yes."
        ]
        assert sum(len(question.candidate_attempts) for question in run.questions) == 24
        assert all(
            [attempt.model_id for attempt in question.candidate_attempts] == ["openai/gpt-5.4-mini", "openai/gpt-5.4"]
            for question in run.questions
        )

        assert (
            await EvaluationRunService.delete_question_set(
                question_set_id=other_question_set_id,
                owner_user_id=owner_user_id,
            )
            is False
        )
        assert (
            await EvaluationRunService.delete_question_set(
                question_set_id=question_set_id,
                owner_user_id=owner_user_id,
            )
            is True
        )
        assert (
            await EvaluationRunService.get_question_set(
                question_set_id=question_set_id,
                owner_user_id=owner_user_id,
            )
            is None
        )
        remaining_run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert remaining_run is not None
        assert remaining_run.question_set_ids == [question_set_id, second_question_set_id]
        with pytest.raises(EvaluationQuestionSetNotFoundError):
            await EvaluationRunService.create_run(
                owner_user_id=owner_user_id,
                question_set_ids=[question_set_id],
                agent_id="agent-a",
                model_ids=["openai/gpt-5.4-mini"],
                judge_agent_id="judge-agent",
                judge_model_id="openai/gpt-5.4-mini",
                execution_principal=principal,
                idempotency_key="question-set-missing-run",
            )
    finally:
        async with database.async_session_factory() as session:
            if run_id is not None:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
            for question_set_id in question_set_ids:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )
            await session.commit()
        await database.close()
