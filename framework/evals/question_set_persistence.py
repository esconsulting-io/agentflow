"""Persist reusable evaluation question sets and their create receipts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.dialects.postgresql import insert as pg_insert

from framework.database.connection import get_database
from framework.database.migration_models import (
    EvaluationQuestionSet,
    EvaluationQuestionSetCreateReceipt,
    EvaluationQuestionSetItem,
)
from framework.evals.datasets import EvaluationQuestionInput
from framework.evals.persistence_ids import evaluation_fingerprint, new_evaluation_id
from framework.evals.run_builder import turn_rows
from framework.utils.datetime_utils import utc_now_aware


@dataclass(frozen=True)
class EvaluationQuestionSetInput:
    """Question-set content supplied by the API boundary."""

    name: str
    questions: Sequence[EvaluationQuestionInput]
    eval_environment: str | None = None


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
    *, owner_user_id: str, idempotency_key: str, question_set: EvaluationQuestionSetInput
) -> str | None:
    async with (await get_database()).async_session_factory() as session:
        receipt = await session.get(EvaluationQuestionSetCreateReceipt, (owner_user_id, idempotency_key))
        if receipt is None:
            return None
        return _check_question_set_create_receipt(receipt, _question_set_create_fingerprint(question_set))


async def create_question_set(
    *,
    owner_user_id: str,
    question_set: EvaluationQuestionSetInput,
    idempotency_key: str | None = None,
) -> str:
    """Persist one reusable question set and arbitrate keyed creates in PostgreSQL."""
    if idempotency_key is None:
        return (await create_question_sets(owner_user_id=owner_user_id, question_sets=[question_set]))[0]
    if not question_set.name or not question_set.questions:
        raise ValueError("Evaluation question sets must contain a name and at least one question")

    fingerprint = _question_set_create_fingerprint(question_set)
    question_set_id = new_evaluation_id("question_set")
    async with (await get_database()).async_session_factory() as session, session.begin():
        claimed = await session.scalar(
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
            receipt = await session.get(EvaluationQuestionSetCreateReceipt, (owner_user_id, idempotency_key))
            if receipt is None:
                raise RuntimeError("The question set create receipt disappeared.")
            return _check_question_set_create_receipt(receipt, fingerprint)

        session.add(_new_question_set_row(question_set_id, owner_user_id, question_set, utc_now_aware()))
    return question_set_id


async def create_question_sets(*, owner_user_id: str, question_sets: Sequence[EvaluationQuestionSetInput]) -> list[str]:
    """Persist multiple reusable question sets in one transaction."""
    if not question_sets or any(not question_set.name or not question_set.questions for question_set in question_sets):
        raise ValueError("Evaluation question sets must contain a name and at least one question")

    now = utc_now_aware()
    question_set_ids = [new_evaluation_id("question_set") for _ in question_sets]
    async with (await get_database()).async_session_factory() as session, session.begin():
        session.add_all(
            _new_question_set_row(question_set_id, owner_user_id, question_set, now)
            for question_set_id, question_set in zip(question_set_ids, question_sets, strict=True)
        )
    return question_set_ids
