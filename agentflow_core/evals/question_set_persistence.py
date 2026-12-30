"""Persist reusable evaluation question sets and their create receipts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    EvaluationQuestionSet,
    EvaluationQuestionSetCreateReceipt,
    EvaluationQuestionSetItem,
)
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.persistence_ids import evaluation_fingerprint, new_evaluation_id
from agentflow_core.evals.run_builder import question_texts, turn_rows
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class EvaluationQuestionSetInput:
    """Question-set content supplied by the API boundary."""

    name: str
    questions: Sequence[EvaluationQuestionInput]
    eval_environment: str | None = None


class EvaluationQuestionSetConflictError(ValueError):
    """The set no longer matches the version used to prepare an edit."""


def check_question_split(existing: EvaluationQuestionSet, questions: Sequence[EvaluationQuestionInput]) -> None:
    if existing.questions:
        reserved = existing.questions[0].turns[0].get("review_split") == "holdout"
        if any((q.turns[0].review_split == "holdout") != reserved for q in questions):
            raise EvaluationQuestionSetConflictError("Keep reserved questions separate from development questions.")


def next_question_set_revision(previous: datetime) -> datetime:
    return max(utc_now_aware(), previous + timedelta(microseconds=1))


async def linked_holdout_ids(session: AsyncSession, question_set_ids: Sequence[str]) -> list[str]:
    links = await session.scalars(
        select(EvaluationQuestionSet.holdout_set_id)
        .where(EvaluationQuestionSet.id.in_(question_set_ids))
        .order_by(EvaluationQuestionSet.id)
    )
    return [link for link in links if link is not None]


class EvaluationQuestionSetCreateConflictError(ValueError):
    """The caller has already saved different content for this create key."""

    def __init__(self, question_set_id: str) -> None:
        super().__init__("Idempotency-Key was already used for different question set content.")
        self.question_set_id = question_set_id


class EvaluationQuestionSetCreateGoneError(LookupError):
    """The caller's create key belongs to a deleted set."""


def _new_question_set_row(
    question_set_id: str, owner_user_id: str, question_set: EvaluationQuestionSetInput, now: datetime
) -> EvaluationQuestionSet:
    return EvaluationQuestionSet(
        id=question_set_id,
        owner_user_id=owner_user_id,
        name=question_set.name,
        eval_environment=question_set.eval_environment,
        created_at=now,
        updated_at=now,
        questions=[
            EvaluationQuestionSetItem(
                id=new_evaluation_id("question_set_item"),
                position=position,
                turns=turn_rows(item.turns),
                scenario_id=item.scenario_id,
                eval_environment=item.eval_environment,
                tool_mocks=[mock.model_dump(mode="json") for mock in item.tool_mocks],
                tool_effects_mode=item.tool_effects_mode,
            )
            for position, item in enumerate(question_set.questions)
        ],
    )


def _new_question_set_rows(
    question_set_id: str, owner_user_id: str, question_set: EvaluationQuestionSetInput, now: datetime
) -> list[EvaluationQuestionSet]:
    reserved = []
    development = []
    for question in question_set.questions:
        if question.turns[0].review_split == "holdout":
            reserved.append(question)
        else:
            development.append(question)
    if not reserved or not development:
        return [_new_question_set_row(question_set_id, owner_user_id, question_set, now)]

    seen = {question_texts(turn_rows(q.turns)) for q in development}
    if any(question_texts(turn_rows(q.turns)) in seen for q in reserved):
        raise ValueError("The same question cannot be used for both improvement and independent testing.")
    holdout = _new_question_set_row(
        new_evaluation_id("question_set"), owner_user_id, replace(question_set, questions=reserved), now
    )
    parent = _new_question_set_row(question_set_id, owner_user_id, replace(question_set, questions=development), now)
    parent.holdout_set_id = holdout.id
    return [holdout, parent]


def _question_set_create_fingerprint(question_set: EvaluationQuestionSetInput) -> str:
    return evaluation_fingerprint(
        {
            "name": question_set.name,
            "eval_environment": question_set.eval_environment,
            "questions": [item.model_dump(mode="json") for item in question_set.questions],
        }
    )


def _check_question_set_create_receipt(receipt: EvaluationQuestionSetCreateReceipt, fingerprint: str) -> str:
    if receipt.question_set_id is None:
        raise EvaluationQuestionSetCreateGoneError
    if receipt.request_fingerprint != fingerprint:
        raise EvaluationQuestionSetCreateConflictError(receipt.question_set_id)
    return receipt.question_set_id


async def replay_question_set_create(
    *,
    owner_user_id: str,
    idempotency_key: str,
    question_set: EvaluationQuestionSetInput,
    session: AsyncSession | None = None,
) -> str | None:
    async with session_scope(await get_database(), session) as scoped:
        receipt = await scoped.get(EvaluationQuestionSetCreateReceipt, (owner_user_id, idempotency_key))
        if receipt is None:
            return None
        return _check_question_set_create_receipt(receipt, _question_set_create_fingerprint(question_set))


async def create_question_set(
    *,
    owner_user_id: str,
    question_set: EvaluationQuestionSetInput,
    idempotency_key: str | None = None,
    session: AsyncSession | None = None,
) -> str:
    """Persist one reusable question set and arbitrate keyed creates in PostgreSQL.

    A caller that passes ``session`` joins its open transaction and owns the commit.
    """
    if idempotency_key is None:
        return (await create_question_sets(owner_user_id=owner_user_id, question_sets=[question_set], session=session))[
            0
        ]
    if not question_set.name or not question_set.questions:
        raise ValueError("Evaluation question sets must contain a name and at least one question")

    fingerprint = _question_set_create_fingerprint(question_set)
    question_set_id = new_evaluation_id("question_set")
    async with write_scope(await get_database(), session) as scoped:
        claimed = await scoped.scalar(
            pg_insert(EvaluationQuestionSetCreateReceipt)
            .values(
                owner_user_id=owner_user_id,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                question_set_id=question_set_id,
            )
            .on_conflict_do_nothing(index_elements=["owner_user_id", "idempotency_key"])
            .returning(EvaluationQuestionSetCreateReceipt.owner_user_id)
        )
        if claimed is None:
            receipt = await scoped.get(EvaluationQuestionSetCreateReceipt, (owner_user_id, idempotency_key))
            if receipt is None:
                raise RuntimeError("The question set create receipt disappeared.")
            return _check_question_set_create_receipt(receipt, fingerprint)

        scoped.add_all(_new_question_set_rows(question_set_id, owner_user_id, question_set, utc_now_aware()))
    return question_set_id


async def create_question_sets(
    *,
    owner_user_id: str,
    question_sets: Sequence[EvaluationQuestionSetInput],
    session: AsyncSession | None = None,
) -> list[str]:
    """Persist multiple reusable question sets in one transaction (the caller's, when it passes ``session``)."""
    if not question_sets or any(not question_set.name or not question_set.questions for question_set in question_sets):
        raise ValueError("Evaluation question sets must contain a name and at least one question")

    now = utc_now_aware()
    question_set_ids = [new_evaluation_id("question_set") for _ in question_sets]
    async with write_scope(await get_database(), session) as scoped:
        scoped.add_all(
            row
            for question_set_id, question_set in zip(question_set_ids, question_sets, strict=True)
            for row in _new_question_set_rows(question_set_id, owner_user_id, question_set, now)
        )
    return question_set_ids
