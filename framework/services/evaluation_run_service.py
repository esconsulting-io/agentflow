"""Persistence for evaluation runs, candidate attempts, and judge attempts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, cast
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.orm import selectinload

from framework.database.connection import get_database
from framework.database.migration_models import (
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationRun,
)
from framework.utils.datetime_utils import utc_now_naive


@dataclass(frozen=True)
class EvaluationCandidateAttemptUpdate:
    """Terminal state captured for one candidate execution."""

    attempt_id: str
    status: Literal["completed", "failed"]
    conversation_id: str | None = None
    error: str | None = None
    judge_attempt_updates: Sequence[EvaluationJudgeAttemptUpdate] = ()


@dataclass(frozen=True)
class EvaluationJudgeAttemptUpdate:
    """Terminal state captured for one judge execution."""

    judge_attempt_id: str
    status: Literal["completed", "failed"]
    conversation_id: str | None = None
    verdict: dict[str, str] | None = None
    error: str | None = None


@dataclass(frozen=True)
class EvaluationQuestionInput:
    """Question content captured when a new evaluation run is created."""

    question: str
    expected_answer: str


class EvaluationRunService:
    """Own evaluation-run persistence without owning agent execution."""

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:24]}"

    @staticmethod
    async def create_run(
        *,
        owner_user_id: str,
        questions: Sequence[EvaluationQuestionInput],
        agent_id: str,
        model_ids: Sequence[str],
        judge_agent_id: str,
        judge_model_id: str,
    ) -> str:
        """Create one run and its complete question-model attempt matrix."""
        if not questions or not agent_id or not model_ids or not judge_agent_id or not judge_model_id:
            raise ValueError("Evaluation run must contain at least one question, one agent, and one model")

        now = utc_now_naive()
        run_id = EvaluationRunService._new_id("eval")

        async with (await get_database()).async_session_factory() as session, session.begin():
            run = EvaluationRun(
                id=run_id,
                owner_user_id=owner_user_id,
                status="running",
                created_at=now,
                updated_at=now,
            )
            session.add(run)

            question_rows = [
                EvaluationQuestion(
                    id=EvaluationRunService._new_id("question"),
                    run_id=run_id,
                    position=position,
                    question=question.question,
                    expected_answer=question.expected_answer,
                )
                for position, question in enumerate(questions)
            ]
            session.add_all(question_rows)
            await session.flush()

            candidate_rows = [
                EvaluationCandidateAttempt(
                    id=EvaluationRunService._new_id("attempt"),
                    question_id=question.id,
                    agent_id=agent_id,
                    model_id=model_id,
                    candidate_position=candidate_position,
                    attempt_number=1,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                for question in question_rows
                for candidate_position, model_id in enumerate(model_ids)
            ]
            session.add_all(candidate_rows)
            await session.flush()
            session.add_all(
                [
                    EvaluationJudgeAttempt(
                        id=EvaluationRunService._new_id("judge"),
                        candidate_attempt_id=attempt.id,
                        judge_agent_id=judge_agent_id,
                        model_id=judge_model_id,
                        attempt_number=1,
                        status="pending",
                        created_at=now,
                        updated_at=now,
                    )
                    for attempt in candidate_rows
                ]
            )

        return run_id

    @staticmethod
    async def finish_run(
        *,
        run_id: str,
        owner_user_id: str,
        attempt_updates: Sequence[EvaluationCandidateAttemptUpdate],
    ) -> None:
        """Persist all candidate outcomes and close the run in one transaction."""
        if not attempt_updates:
            raise ValueError("Evaluation run must contain at least one attempt outcome")

        now = utc_now_naive()
        statuses = {update.status for update in attempt_updates}
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            run = await session.scalar(
                select(EvaluationRun)
                .where(
                    EvaluationRun.id == run_id,
                    EvaluationRun.owner_user_id == owner_user_id,
                )
                .with_for_update()
            )
            if run is None:
                raise ValueError(f"Evaluation run '{run_id}' was not found")
            current_status = cast(str, run.status)
            if current_status != "running":
                raise ValueError(f"Evaluation run '{run_id}' is already {current_status}")

            attempt_ids = [item.attempt_id for item in attempt_updates]
            if len(set(attempt_ids)) != len(attempt_ids):
                raise ValueError("Evaluation run outcome updates must contain each attempt exactly once")
            expected_attempt_ids = set(
                await session.scalars(
                    select(EvaluationCandidateAttempt.id)
                    .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
                    .where(EvaluationQuestion.run_id == run_id)
                )
            )
            if set(attempt_ids) != expected_attempt_ids:
                raise ValueError("Evaluation run outcome updates must match the run's attempts exactly")

            judge_updates = [
                judge_update
                for attempt_update in attempt_updates
                for judge_update in attempt_update.judge_attempt_updates
            ]
            judge_attempt_ids = [update.judge_attempt_id for update in judge_updates]
            expected_judge_attempt_ids = set(
                await session.scalars(
                    select(EvaluationJudgeAttempt.id)
                    .join(
                        EvaluationCandidateAttempt,
                        EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id,
                    )
                    .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
                    .where(EvaluationQuestion.run_id == run_id)
                )
            )
            if len(set(judge_attempt_ids)) != len(judge_attempt_ids):
                raise ValueError("Evaluation run judge outcomes must contain each judge attempt exactly once")
            if set(judge_attempt_ids) != expected_judge_attempt_ids:
                raise ValueError("Evaluation run judge outcomes must match the run's judge attempts exactly")

            await session.execute(
                update(EvaluationCandidateAttempt),
                [
                    {
                        "id": item.attempt_id,
                        "status": item.status,
                        "conversation_id": item.conversation_id,
                        "error": item.error,
                        "updated_at": now,
                    }
                    for item in attempt_updates
                ],
            )
            if judge_updates:
                await session.execute(
                    update(EvaluationJudgeAttempt),
                    [
                        {
                            "id": item.judge_attempt_id,
                            "status": item.status,
                            "conversation_id": item.conversation_id,
                            "verdict": item.verdict,
                            "error": item.error,
                            "updated_at": now,
                        }
                        for item in judge_updates
                    ],
                )
            judge_statuses = {update.status for update in judge_updates}
            run_status = (
                "completed"
                if statuses == {"completed"} and (not expected_judge_attempt_ids or judge_statuses == {"completed"})
                else "failed"
            )
            run.status = run_status
            run.updated_at = now

    @staticmethod
    async def get_run(*, run_id: str, owner_user_id: str) -> EvaluationRun | None:
        database = await get_database()
        async with database.async_session_factory() as session:
            return await session.scalar(
                select(EvaluationRun)
                .where(
                    EvaluationRun.id == run_id,
                    EvaluationRun.owner_user_id == owner_user_id,
                )
                .options(
                    selectinload(EvaluationRun.questions)
                    .selectinload(EvaluationQuestion.candidate_attempts)
                    .selectinload(EvaluationCandidateAttempt.judge_attempts)
                )
            )

    @staticmethod
    async def list_runs(
        *,
        owner_user_id: str,
        limit: int,
        offset: int,
    ) -> tuple[list[EvaluationRun], int]:
        database = await get_database()
        async with database.async_session_factory() as session:
            where_clause = EvaluationRun.owner_user_id == owner_user_id
            total = int(await session.scalar(select(func.count()).select_from(EvaluationRun).where(where_clause)) or 0)
            result = await session.scalars(
                select(EvaluationRun)
                .where(where_clause)
                .options(
                    selectinload(EvaluationRun.questions)
                    .selectinload(EvaluationQuestion.candidate_attempts)
                    .selectinload(EvaluationCandidateAttempt.judge_attempts)
                )
                .order_by(EvaluationRun.created_at.desc(), EvaluationRun.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return list(result), total
