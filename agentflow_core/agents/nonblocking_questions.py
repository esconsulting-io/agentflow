"""Durable state for ``ask_question``.

A non-blocking question completes its tool call immediately, so its answer can
arrive mid-turn, after the turn ended, or after a process restart. The
``nonblocking_questions`` row is the single source of truth for the pending ->
answered transition. Answering appends a ``question_answered`` system event
(the model-visible and timeline-visible record) and enqueues the after-turn
follow-up in the same transaction. A running root turn receives the event
through the mid-turn delivery rail and stamps the row, which tells the
follow-up to stand down.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import TYPE_CHECKING, Any, Literal
from xml.sax.saxutils import escape

import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.chat_runs.agent_chat_runtime import start_conversation_run
from agentflow_core.chat_runs.question_manager import validate_question_answers
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.base import (
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    SYSTEM_EVENT_PART_TYPE,
    ConversationPartData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.outbox_contract import HANDLER_QUESTION_ANSWER_FOLLOW_UP
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution.scoped_runtime import runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.question_models import (
    QuestionAnswer,
    QuestionItem,
    QuestionPermissionError,
    QuestionRequest,
    agent_question_item,
)
from agentflow_core.models.system_events import (
    QUESTION_ANSWERS_METADATA_KEY,
    QUESTION_REQUEST_ID_METADATA_KEY,
    SystemEventKind,
    build_system_event,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.validation import is_exact_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

NonblockingQuestionStatus = Literal["pending", "answered"]


@dataclass(frozen=True, slots=True)
class NonblockingQuestionRecord:
    id: str
    conversation_id: str
    user_id: str
    call_id: str
    root_call_id: str
    questions: tuple[QuestionItem, ...]
    status: NonblockingQuestionStatus
    answers: dict[str, QuestionAnswer] | None
    answer_part_id: str | None
    delivered_root_call_id: str | None


QUESTION_ANSWER_FOLLOW_UP_TRIGGER_TYPE = "question_answer_follow_up"


def _follow_up_digest(request_id: str) -> str:
    return hashlib.sha256(request_id.encode()).hexdigest()[:32]


def question_answer_follow_up_seed_part_id(request_id: str) -> str:
    """Deterministic hidden user-part id for one answer's follow-up."""
    return f"msg_question_answer_{_follow_up_digest(request_id)}"


def question_answer_follow_up_call_id(request_id: str) -> str:
    """Deterministic root call id for one answer's follow-up run (unique in ``conversation_runs``)."""
    return f"question_follow_up_{_follow_up_digest(request_id)}"


def question_answered_part_id(request_id: str) -> str:
    """Deterministic id of the ``question_answered`` system event for one request."""
    return f"ctx_question_answered_{request_id}"


def _exact_id(value: str | None, field_name: str) -> str:
    if not is_exact_str(value):
        raise ValueError(f"Non-blocking question requires {field_name} as a non-empty exact string")
    return value


def _record_from_row(row: Any) -> NonblockingQuestionRecord:
    return NonblockingQuestionRecord(
        id=row.id,
        conversation_id=row.conversation_id,
        user_id=row.user_id,
        call_id=row.call_id,
        root_call_id=row.root_call_id,
        questions=tuple(agent_question_item(question) for question in row.questions),
        status=row.status,
        answers=row.answers,
        answer_part_id=row.answer_part_id,
        delivered_root_call_id=row.delivered_root_call_id,
    )


async def create_nonblocking_question(
    request: QuestionRequest, *, root_call_id: str, session: AsyncSession | None = None
) -> None:
    """Persist a pending non-blocking question before the client can see it."""
    params = {
        "id": _exact_id(request.id, "id"),
        "conversation_id": _exact_id(request.conversation_id, "conversation_id"),
        "user_id": _exact_id(request.user_id, "user_id"),
        "call_id": _exact_id(request.call_id, "call_id"),
        "root_call_id": _exact_id(root_call_id, "root_call_id"),
        "questions": json.dumps([question.model_dump(mode="json") for question in request.questions]),
    }
    db = await get_database()
    async with write_scope(db, session) as write_session:
        await write_session.execute(
            sa.text(
                """
                INSERT INTO nonblocking_questions (id, conversation_id, user_id, call_id, root_call_id, questions)
                VALUES (:id, :conversation_id, :user_id, :call_id, :root_call_id, CAST(:questions AS jsonb))
                """
            ),
            params,
        )


async def get_nonblocking_question(
    request_id: str, *, session: AsyncSession | None = None
) -> NonblockingQuestionRecord | None:
    db = await get_database()
    async with session_scope(db, session) as read_session:
        result = await read_session.execute(
            sa.text("SELECT * FROM nonblocking_questions WHERE id = :id"),
            {"id": request_id},
        )
        row = result.first()
    return _record_from_row(row) if row is not None else None


def _render_answer(question: QuestionItem, answer: QuestionAnswer) -> str:
    labels = {option.id: option.label for option in question.options}
    values = answer if isinstance(answer, list) else [answer]
    return ", ".join(labels.get(value, value) for value in values)


def render_question_answer_body(
    questions: Sequence[QuestionItem],
    answers: dict[str, QuestionAnswer],
) -> str:
    """Model-facing body: the user's late answer and how to reconcile it."""
    if not answers:
        prompts = "\n".join(f"Question: {escape(question.prompt)}" for question in questions)
        return (
            f"The user skipped these questions:\n{prompts}\n"
            "Do not ask again, guess the answers or treat the skip as approval. "
            "Complete independent work and identify any action that remains blocked."
        )
    lines = ["The user answered:"]
    for question in questions:
        if question.id not in answers:
            continue
        lines.append(f"Question: {escape(question.prompt)}")
        lines.append(f"Answer: {escape(_render_answer(question, answers[question.id]))}")
    return "\n".join(lines)


async def answer_nonblocking_question(
    *,
    request_id: str,
    responder: str,
    answers: dict[str, str | list[str]],
    principal: AuthenticatedPrincipal,
    session: AsyncSession | None = None,
) -> bool:
    """Resolve a pending non-blocking question exactly once with answers or an explicit skip.

    Resolves the request before judging the payload, in the same order as the
    blocking path: unknown or already answered returns ``False`` ("not found,
    expired, or already processed"), a responder other than the asking user
    raises ``QuestionPermissionError``, and only an answerable request raises
    ``ValueError`` for answers that do not fit its questions. The conditional
    pending -> answered flip still decides a race between two valid answers.

    A caller that passes ``session`` joins its open transaction and owns the commit.
    The inline follow-up apply and the stream notification need committed rows, so a
    joined call skips them: the outbox drain applies the follow-up and the caller
    notifies the conversation stream after it commits.
    """
    record = await get_nonblocking_question(request_id, session=session)
    if record is None:
        return False
    if responder != record.user_id:
        raise QuestionPermissionError(responder, request_id)
    if record.status != "pending":
        return False
    # A closed request stores the submitted map. Only an explicit empty map means skip.
    normalized_answers = validate_question_answers(record.questions, answers) if answers != {} else {}

    part_id = question_answered_part_id(request_id)
    event = build_system_event(
        kind=SystemEventKind.QUESTION_ANSWERED_ASYNC,
        trigger_display="Question answered" if normalized_answers else "Question skipped",
        body=render_question_answer_body(record.questions, normalized_answers),
        attrs={"request_id": request_id},
        metadata={
            QUESTION_REQUEST_ID_METADATA_KEY: request_id,
            QUESTION_ANSWERS_METADATA_KEY: normalized_answers,
        },
    )
    # A seq lost to a concurrent answer is a harmless gap in the conversation counter.
    seq = await conversation_part_store.reserve_conversation_part_seq_block(
        record.conversation_id, block_size=1, session=session
    )
    if principal.runtime_budget_context is None:
        raise ValueError("Question answer follow-up requires the caller's trusted budget context")
    follow_up_payload = {
        "conversation_id": record.conversation_id,
        "user_id": record.user_id,
        "request_id": request_id,
        "model_policy_overlay": (
            overlay.to_payload() if (overlay := runtime_model_policy_overlay(principal)) is not None else None
        ),
        "budget_context": principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
    }

    runtime_scope_snapshot = RuntimeScopeSnapshot.capture(principal)
    follow_up_payload["runtime_scope_snapshot"] = (
        runtime_scope_snapshot.to_payload() if runtime_scope_snapshot is not None else None
    )
    db = await get_database()
    async with write_scope(db, session) as write_session:
        transitioned = await write_session.execute(
            sa.text(
                """
                UPDATE nonblocking_questions
                SET status = 'answered',
                    answers = CAST(:answers AS jsonb),
                    responder = :responder,
                    answer_part_id = :answer_part_id,
                    answered_at = :answered_at
                WHERE id = :id AND status = 'pending'
                RETURNING id
                """
            ),
            {
                "id": request_id,
                "answers": json.dumps(normalized_answers),
                "responder": responder,
                "answer_part_id": part_id,
                "answered_at": utc_now_aware(),
            },
        )
        if transitioned.first() is None:
            return False
        follow_up_run_id = await _open_follow_up_run_unless_root_active(
            write_session,
            conversation_id=record.conversation_id,
            user_id=record.user_id,
            request_id=request_id,
        )
        await ConversationPartStore(db).create_conversation_part(
            ConversationPartData(
                id=part_id,
                conversation_id=record.conversation_id,
                part_type=SYSTEM_EVENT_PART_TYPE,
                seq=seq,
                content=event.content,
                extra_metadata=event.extra_metadata,
                started_at=utc_now_aware(),
                completed_at=utc_now_aware(),
            ),
            session=write_session,
        )
        outbox_id = await enqueue_outbox_in_session(write_session, HANDLER_QUESTION_ANSWER_FOLLOW_UP, follow_up_payload)
    if session is None:
        schedule_outbox_apply(outbox_id, HANDLER_QUESTION_ANSWER_FOLLOW_UP, follow_up_payload)
        await notify_conversation_stream_changed(record.conversation_id)
    logger.info(
        "Non-blocking question resolved",
        event="nonblocking_question.answered" if normalized_answers else "nonblocking_question.skipped",
        data={
            "request_id": request_id,
            "conversation_id": record.conversation_id,
            "answer_part_id": part_id,
            "follow_up_run_id": follow_up_run_id,
        },
    )
    return True


async def _open_follow_up_run_unless_root_active(
    session: Any,
    *,
    conversation_id: str,
    user_id: str,
    request_id: str,
) -> str | None:
    """Open the follow-up's root run in the answer transaction, unless a root run is already in flight.

    An in-flight root run receives the answer through the mid-turn delivery
    rail, so it gets no second run. Otherwise the follow-up is visible as an
    active generation from the moment the answer commits; the follow-up job
    adopts this run by its deterministic root call id and settles it.
    """
    result = await session.execute(
        sa.text(
            """
            SELECT
                c.agent_id,
                EXISTS (
                    SELECT 1
                    FROM conversation_runs r
                    WHERE r.conversation_id = c.id
                      AND r.status = ANY(CAST(:in_flight AS VARCHAR(50)[]))
                ) AS root_active
            FROM conversations c
            WHERE c.id = :conversation_id
            """
        ),
        {"conversation_id": conversation_id, "in_flight": sorted(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES)},
    )
    row = result.one()
    if row.root_active:
        return None
    if not isinstance(row.agent_id, str) or not row.agent_id:
        raise RuntimeError(f"Conversation {conversation_id!r} has no agent to answer a non-blocking question")
    return await start_conversation_run(
        conversation_id=conversation_id,
        message_id=question_answer_follow_up_seed_part_id(request_id),
        root_call_id=question_answer_follow_up_call_id(request_id),
        user_id=user_id,
        agent_id=row.agent_id,
        stream=False,
        origin_type=QUESTION_ANSWER_FOLLOW_UP_TRIGGER_TYPE,
        # The user's answer drives this turn; background wakes yield to it.
        execution_kind="foreground",
        session=session,
    )


async def mark_nonblocking_question_answers_delivered(
    *, answer_part_ids: Sequence[str], root_call_id: str, session: AsyncSession | None = None
) -> None:
    """Record that a running root turn received these answers through the mid-turn rail."""
    if not answer_part_ids:
        raise ValueError("answer_part_ids must name at least one delivered answer part")
    db = await get_database()
    async with write_scope(db, session) as write_session:
        await write_session.execute(
            sa.text(
                """
                UPDATE nonblocking_questions
                SET delivered_root_call_id = :root_call_id
                WHERE answer_part_id = ANY(CAST(:answer_part_ids AS VARCHAR(255)[])) AND delivered_root_call_id IS NULL
                """
            ),
            {"answer_part_ids": list(answer_part_ids), "root_call_id": _exact_id(root_call_id, "root_call_id")},
        )


async def nonblocking_question_answer_reached_a_turn(
    *, request_id: str, follow_up_seed_part_id: str, session: AsyncSession | None = None
) -> bool:
    """Whether a root turn already saw this answer, so no follow-up turn is needed.

    True when the mid-turn rail delivered it, or when any later root turn (a new
    user message or another hidden follow-up seed) started after the answer and
    therefore rebuilt history that contains it. The follow-up's own seed is
    excluded so a retried follow-up still runs.
    """
    db = await get_database()
    async with session_scope(db, session) as read_session:
        result = await read_session.execute(
            sa.text(
                """
                SELECT
                    q.delivered_root_call_id IS NOT NULL
                    OR EXISTS (
                        SELECT 1
                        FROM conversation_parts later
                        WHERE later.conversation_id = q.conversation_id
                          AND later.parent_call_id IS NULL
                          AND later.part_type = 'user'
                          AND later.replaced_at IS NULL
                          AND later.seq > answer.seq
                          AND later.id <> :follow_up_seed_part_id
                    ) AS reached
                FROM nonblocking_questions q
                JOIN conversation_parts answer ON answer.id = q.answer_part_id
                WHERE q.id = :id AND q.status = 'answered'
                """
            ),
            {"id": request_id, "follow_up_seed_part_id": follow_up_seed_part_id},
        )
        row = result.first()
    if row is None:
        raise ValueError(f"Non-blocking question {request_id!r} has no recorded answer")
    return bool(row.reached)


__all__ = [
    "NonblockingQuestionRecord",
    "answer_nonblocking_question",
    "create_nonblocking_question",
    "get_nonblocking_question",
    "mark_nonblocking_question_answers_delivered",
    "nonblocking_question_answer_reached_a_turn",
    "QUESTION_ANSWER_FOLLOW_UP_TRIGGER_TYPE",
    "question_answer_follow_up_call_id",
    "question_answer_follow_up_seed_part_id",
    "question_answered_part_id",
    "render_question_answer_body",
]
