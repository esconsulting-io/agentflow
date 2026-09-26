"""Real PostgreSQL coverage for reusable evaluation question sets."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.endpoints.evals import list_evaluation_question_sets
from framework.database.connection import _tenant_database_registry, get_database, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.evals.question_sets import find_packaged_question_set
from framework.llm.model_registry import ReasoningConfig
from framework.services.evaluation_run_service import (
    EvaluationCandidateConfig,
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


async def test_question_set_is_owner_scoped_and_run_questions_are_snapshotted(processing_tenant: str) -> None:
    database = await get_database()
    owner_user_id = canonical_test_user_id(f"eval-question-set-{uuid4().hex}")
    other_user_id = canonical_test_user_id(f"eval-question-set-other-{uuid4().hex}")
    principal = authenticated_principal_fixture(
        user_id=owner_user_id,
        tenant_name=processing_tenant,
    )
    question_set_ids: list[str] = []
    run_id: str | None = None
    job_id: str | None = None

    try:
        packaged = find_packaged_question_set("packaged:agentflow:demo:demo_smoke")
        assert packaged is not None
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

        other_tenant = f"eval-isolation-{uuid4().hex[:12]}"
        provisioner = TenantProvisioner()
        if not await provisioner.create_database(other_tenant):
            raise RuntimeError(f"Disposable evaluation tenant already exists: {other_tenant}")
        try:
            await provisioner.run_migrations(other_tenant)
            other_tenant_principal = authenticated_principal_fixture(
                user_id=owner_user_id,
                tenant_name=other_tenant,
            )
            async with tenant_context(other_tenant):
                other_tenant_sets = await list_evaluation_question_sets(
                    limit=50,
                    offset=0,
                    current_user=other_tenant_principal,
                )

            other_tenant_set_ids = {item.id for item in other_tenant_sets.question_sets}
            assert question_set_id not in other_tenant_set_ids
            assert packaged.id in other_tenant_set_ids
        finally:
            other_tenant_database = _tenant_database_registry.detach_for_testing(other_tenant)
            if other_tenant_database is not None:
                await other_tenant_database.close()
            result = await provisioner.deprovision_tenant(
                other_tenant,
                force=True,
                deprovision_s3_bucket=False,
            )
            if not result.database_dropped:
                raise RuntimeError(f"Disposable evaluation tenant was not dropped: {other_tenant}")

        run_id = await EvaluationRunService.create_run(
            owner_user_id=owner_user_id,
            question_set_ids=[question_set_id, second_question_set_id, packaged.id],
            agent_id="agent-a",
            candidates=[
                EvaluationCandidateConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig()),
                EvaluationCandidateConfig(model_id="openai/gpt-5.4", reasoning=ReasoningConfig()),
            ],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
            execution_principal=principal,
            idempotency_key=f"question-set-snapshot-{uuid4().hex}",
        )
        queued_run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert queued_run is not None
        job_id = queued_run.active_job_id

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
        assert run.question_set_ids == [question_set_id, second_question_set_id, packaged.id]
        assert [item.question for item in run.questions] == [
            *(item.question for item in questions),
            "Safe?",
            *(question for question, _ in packaged.questions),
        ]
        assert [item.eval_environment for item in run.questions] == [
            *(["demo"] * len(questions)),
            "core",
            *([packaged.eval_environment] * len(packaged.questions)),
        ]
        assert [item.expected_answer for item in run.questions] == [
            *(item.expected_answer for item in questions),
            "Yes.",
            *(answer for _, answer in packaged.questions),
        ]
        assert [[attempt.model_id for attempt in question.candidate_attempts] for question in run.questions] == [
            ["openai/gpt-5.4-mini", "openai/gpt-5.4"]
        ] * len(run.questions)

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
        assert remaining_run.question_set_ids == [question_set_id, second_question_set_id, packaged.id]
        with pytest.raises(EvaluationQuestionSetNotFoundError):
            await EvaluationRunService.create_run(
                owner_user_id=owner_user_id,
                question_set_ids=[question_set_id],
                agent_id="agent-a",
                candidates=[EvaluationCandidateConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
                judge_agent_id="judge-agent",
                judge_model_id="openai/gpt-5.4-mini",
                execution_principal=principal,
                idempotency_key=f"missing-question-set-{uuid4().hex}",
            )
    finally:
        async with database.async_session_factory() as session, session.begin():
            if job_id is not None:
                await session.execute(text("DELETE FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id})
            if run_id is not None:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
            for question_set_id in question_set_ids:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )
