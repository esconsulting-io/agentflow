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
    EvaluationQuestionSet,
    EvaluationQuestionSetItem,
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


@dataclass(frozen=True)
class EvaluationQuestionSetInput:
    """Question-set content supplied by the API boundary."""

    name: str
    questions: Sequence[EvaluationQuestionInput]


class EvaluationQuestionSetNotFoundError(LookupError):
    """The requested question set is not owned by the caller."""


class EvaluationRunService:
    """Own evaluation-run persistence without owning agent execution."""

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:24]}"

    @staticmethod
    async def create_run(
        *,
        owner_user_id: str,
        question_set_id: str,
        agent_id: str,
        model_ids: Sequence[str],
        judge_agent_id: str,
        judge_model_id: str,
    ) -> str:
        """Create one run and its complete question-model attempt matrix."""
        if not question_set_id or not agent_id or not model_ids or not judge_agent_id or not judge_model_id:
            raise ValueError("Evaluation run must contain a question set, one agent, and one model")

        now = utc_now_naive()
        run_id = EvaluationRunService._new_id("eval")

        async with (await get_database()).async_session_factory() as session, session.begin():
            question_set = await session.scalar(
                select(EvaluationQuestionSet)
                .where(
                    EvaluationQuestionSet.id == question_set_id,
                    EvaluationQuestionSet.owner_user_id == owner_user_id,
                )
                .options(selectinload(EvaluationQuestionSet.questions))
                .with_for_update()
            )
            if question_set is None:
                raise EvaluationQuestionSetNotFoundError(question_set_id)

            run = EvaluationRun(
                id=run_id,
                owner_user_id=owner_user_id,
                status="running",
                question_set_id=question_set_id,
                created_at=now,
                updated_at=now,
            )
            session.add(run)

            question_rows = [
                EvaluationQuestion(
                    id=EvaluationRunService._new_id("question"),
                    run_id=run_id,
                    position=position,
                    question=item.question,
                    expected_answer=item.expected_answer,
                )
                for position, item in enumerate(question_set.questions)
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
    async def create_question_set(*, owner_user_id: str, question_set: EvaluationQuestionSetInput) -> str:
        """Persist one reusable question set and its ordered contents."""
        if not question_set.name or not question_set.questions:
            raise ValueError("Evaluation question set must contain a name and at least one question")

        now = utc_now_naive()
        question_set_id = EvaluationRunService._new_id("question_set")
        async with (await get_database()).async_session_factory() as session, session.begin():
            session.add(
                EvaluationQuestionSet(
                    id=question_set_id,
                    owner_user_id=owner_user_id,
                    name=question_set.name,
                    created_at=now,
                    updated_at=now,
                    questions=[
                        EvaluationQuestionSetItem(
                            id=EvaluationRunService._new_id("question_set_item"),
                            position=position,
                            question=item.question,
                            expected_answer=item.expected_answer,
                        )
                        for position, item in enumerate(question_set.questions)
                    ],
                )
            )
        return question_set_id

    @staticmethod
    async def get_question_set(*, question_set_id: str, owner_user_id: str) -> EvaluationQuestionSet | None:
        database = await get_database()
        async with database.async_session_factory() as session:
            return await session.scalar(
                select(EvaluationQuestionSet)
                .where(
                    EvaluationQuestionSet.id == question_set_id,
                    EvaluationQuestionSet.owner_user_id == owner_user_id,
                )
                .options(selectinload(EvaluationQuestionSet.questions))
            )

    @staticmethod
    async def list_question_sets(
        *, owner_user_id: str, limit: int, offset: int
    ) -> tuple[list[EvaluationQuestionSet], int]:
        database = await get_database()
        async with database.async_session_factory() as session:
            where_clause = EvaluationQuestionSet.owner_user_id == owner_user_id
            total = int(
                await session.scalar(select(func.count()).select_from(EvaluationQuestionSet).where(where_clause)) or 0
            )
            result = await session.scalars(
                select(EvaluationQuestionSet)
                .where(where_clause)
                .options(selectinload(EvaluationQuestionSet.questions))
                .order_by(EvaluationQuestionSet.updated_at.desc(), EvaluationQuestionSet.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return list(result), total

    @staticmethod
    async def replace_question_set(
        *, owner_user_id: str, question_set_id: str, question_set: EvaluationQuestionSetInput
    ) -> bool:
        """Replace a set's editable content without changing existing run snapshots."""
        if not question_set.name or not question_set.questions:
            raise ValueError("Evaluation question set must contain a name and at least one question")

        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            existing = await session.scalar(
                select(EvaluationQuestionSet)
                .where(
                    EvaluationQuestionSet.id == question_set_id,
                    EvaluationQuestionSet.owner_user_id == owner_user_id,
                )
                .options(selectinload(EvaluationQuestionSet.questions))
                .with_for_update()
            )
            if existing is None:
                return False
            existing.name = question_set.name
            existing.updated_at = now
            existing.questions.clear()
            await session.flush()
            existing.questions.extend(
                EvaluationQuestionSetItem(
                    id=EvaluationRunService._new_id("question_set_item"),
                    position=position,
                    question=item.question,
                    expected_answer=item.expected_answer,
                )
                for position, item in enumerate(question_set.questions)
            )
        return True

    @staticmethod
    async def delete_question_set(*, owner_user_id: str, question_set_id: str) -> bool:
        """Delete an owned question set while preserving any run snapshots."""
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            existing = await session.scalar(
                select(EvaluationQuestionSet)
                .where(
                    EvaluationQuestionSet.id == question_set_id,
                    EvaluationQuestionSet.owner_user_id == owner_user_id,
                )
                .with_for_update()
            )
            if existing is None:
                return False
            await session.delete(existing)
        return True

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
            expected_judge_attempt_rows = (
                await session.execute(
                    select(EvaluationJudgeAttempt.id, EvaluationJudgeAttempt.candidate_attempt_id)
                    .join(
                        EvaluationCandidateAttempt,
                        EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id,
                    )
                    .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
                    .where(EvaluationQuestion.run_id == run_id)
                )
            ).all()
            judge_attempt_owner = {row.id: row.candidate_attempt_id for row in expected_judge_attempt_rows}
            for attempt_update in attempt_updates:
                candidate_judge_updates = list(attempt_update.judge_attempt_updates)
                candidate_judge_ids = [update.judge_attempt_id for update in candidate_judge_updates]
                expected_candidate_judge_ids = {
                    judge_attempt_id
                    for judge_attempt_id, candidate_attempt_id in judge_attempt_owner.items()
                    if candidate_attempt_id == attempt_update.attempt_id
                }
                if len(set(candidate_judge_ids)) != len(candidate_judge_ids):
                    raise ValueError(
                        f"Evaluation candidate '{attempt_update.attempt_id}' must contain each judge attempt "
                        "exactly once"
                    )
                if set(candidate_judge_ids) != expected_candidate_judge_ids:
                    raise ValueError(
                        f"Evaluation candidate '{attempt_update.attempt_id}' judge outcomes must match "
                        "its judge attempts"
                    )

            expected_judge_attempt_ids = set(judge_attempt_owner)
            for judge_update in judge_updates:
                if judge_update.status == "completed" and judge_update.verdict is None:
                    raise ValueError("Completed evaluation judge outcomes must include a verdict")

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
