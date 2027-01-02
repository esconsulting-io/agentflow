"""Personal inbox actions shared by REST and MCP."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
import hashlib
import json
from typing import get_args
from uuid import UUID, uuid4

from pydantic import ValidationError
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agents.nonblocking_questions import answer_nonblocking_question
from agentflow_core.chat_runs.question_manager import validate_question_answers
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import resolved_tenant_name, tenant_session_scope, tenant_write_scope
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.migration_models import DecisionRequest
from agentflow_core.decision_requests import storage
from agentflow_core.decision_requests.errors import (
    DecisionConflict,
    DecisionError,
    DecisionForbidden,
    DecisionInboxDisabled,
    DecisionInvalid,
    DecisionLimitExceeded,
    DecisionNotFound,
    DecisionUnavailable,
)
from agentflow_core.decision_requests.models import (
    AnswerDecision,
    CreateDecision,
    Decision,
    DecisionFilter,
    DecisionPage,
    InboxContext,
)
from agentflow_core.identity.authorization import principal_is_chat_only
from agentflow_core.models.question_models import QuestionAnswer, QuestionPermissionError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment

__all__ = [
    "answer_decision",
    "create_decision",
    "get_decision",
    "list_decisions",
    "withdraw_decision",
]

MAX_PENDING = 500
MAX_PER_MINUTE = 30
MAX_PAGE = 200
logger = get_logger()


def _record(ctx: InboxContext, outcome: str) -> None:
    channel = "mcp" if ctx.connection_id is not None else "rest"
    safe_increment("decision_requests.events", tags=[f"outcome:{outcome}", f"channel:{channel}"])
    logger.info("Decision request event", event="decision_request." + outcome, data={"channel": channel})


@contextmanager
def _owner(ctx: InboxContext) -> Iterator[str]:
    try:
        if not settings.DECISION_INBOX_ENABLED:
            raise DecisionInboxDisabled
        principal = ctx.principal
        if (
            principal.tenant_name != ctx.tenant
            or principal.principal_kind != "human"
            or principal_is_chat_only(principal)
            or principal.is_runtime_session
            or principal.runtime_scope_path
            or settings.RUNTIME_SCOPE_PARTITIONING_ENABLED
            or settings.AGENTFLOW_RUNTIME_AUTH_PROVIDER != "default"
            or settings.AGENTFLOW_SCOPE_DIRECTORY_PROVIDER != "default"
            or settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER != "default"
            or ctx.tenant != resolved_tenant_name()
        ):
            raise DecisionForbidden
        yield principal.user_id
    except DecisionError:
        _record(ctx, "refused")
        raise
    except SQLAlchemyError:
        # Database exceptions can include SQL parameters, including free text and answers.
        _record(ctx, "failed")
        raise DecisionUnavailable from None
    except Exception:
        _record(ctx, "failed")
        raise


def _check_id(decision_id: str) -> None:
    try:
        if not isinstance(decision_id, str) or str(UUID(decision_id)) != decision_id:
            raise DecisionInvalid
    except ValueError:
        raise DecisionInvalid from None


async def _admit(session: AsyncSession, user_id: str) -> None:
    pending = sa.select(sa.func.count()).where(
        DecisionRequest.user_id == user_id, DecisionRequest.status == storage.PENDING
    )
    recent = sa.select(sa.func.count()).where(
        DecisionRequest.user_id == user_id,
        DecisionRequest.created_at >= sa.func.statement_timestamp() - timedelta(minutes=1),
    )
    counts = (
        await session.execute(
            sa.select(pending.scalar_subquery().label("pending"), recent.scalar_subquery().label("recent"))
        )
    ).one()
    if counts.pending >= MAX_PENDING or counts.recent >= MAX_PER_MINUTE:
        raise DecisionLimitExceeded


async def create_decision(ctx: InboxContext, payload: CreateDecision) -> tuple[Decision, bool]:
    """Serialize admission by tenant and person. Idempotent replays always precede quota checks."""
    with _owner(ctx) as user_id:
        digest = hashlib.sha256(json.dumps(payload.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
        async with tenant_write_scope(None) as session:
            await session.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"decision_requests:{ctx.tenant}:{user_id}"},
            )
            original = await session.scalar(
                sa.select(DecisionRequest).where(
                    DecisionRequest.user_id == user_id, DecisionRequest.idempotency_key == payload.idempotency_key
                )
            )
            if original is not None:
                if original.request_hash != digest:
                    raise DecisionConflict
                return storage.external_decision(original), False
            await _admit(session, user_id)
            request = DecisionRequest(
                id=str(uuid4()),
                user_id=user_id,
                title=payload.title,
                context=payload.context,
                questions=[payload.question().model_dump(mode="json")],
                recommended_option_id=payload.recommended_option_id,
                source=payload.source,
                link=payload.link,
                due_at=payload.due_at,
                client_id=ctx.client_id,
                idempotency_key=payload.idempotency_key,
                request_hash=digest,
                created_at=sa.func.statement_timestamp(),
            )
            session.add(request)
            await session.flush()
            result = storage.external_decision(request)
        _record(ctx, "created")
        return result, True


async def list_decisions(
    ctx: InboxContext, *, status: DecisionFilter = "pending", limit: int = 50, cursor: str | None = None
) -> DecisionPage:
    with _owner(ctx):
        if status not in get_args(DecisionFilter) or type(limit) is not int or not 1 <= limit <= MAX_PAGE:
            raise DecisionInvalid
        if cursor is not None and not isinstance(cursor, str):
            raise DecisionInvalid
        async with tenant_session_scope(None) as session:
            return await storage.page(session, ctx, status, limit, cursor)


async def get_decision(ctx: InboxContext, decision_id: str) -> Decision:
    with _owner(ctx) as user_id:
        _check_id(decision_id)
        async with tenant_session_scope(None) as session:
            return await storage.read_decision(session, user_id, decision_id)


async def _answer_chat(
    session: AsyncSession, ctx: InboxContext, decision_id: str, answers: dict[str, QuestionAnswer] | None
) -> Decision:
    owner = ctx.principal.user_id
    question = await storage.read_question(session, owner, decision_id, lock=True)
    if question.status != "pending":
        raise DecisionConflict
    if answers is None:
        raise DecisionInvalid
    # The chat renderer expands option IDs to labels. Accept each selection once
    # and at most one custom entry, including after chat strips freeform text.
    for item in question.questions:
        selection = answers.get(item.id)
        if not isinstance(selection, list):
            continue
        if len(selection) > len(item.options) + 1:
            raise DecisionInvalid
        selected = {value.strip() for value in selection}
        option_ids = {option.id for option in item.options}
        if len(selected) != len(selection) or len(selected - option_ids) > 1:
            raise DecisionInvalid
    if ctx.principal.runtime_budget_context is None:
        raise DecisionForbidden
    try:
        resolved = await answer_nonblocking_question(
            request_id=decision_id, responder=owner, answers=answers, principal=ctx.principal, session=session
        )
    except QuestionPermissionError:
        raise DecisionNotFound from None
    except ValueError:
        raise DecisionInvalid from None
    # Recheck access after waiting on concurrent writes. Lost access rolls back the entire follow-up.
    updated = await storage.read_question(session, owner, decision_id)
    if not resolved:
        raise DecisionConflict
    return updated


async def _close(ctx: InboxContext, decision_id: str, answers: dict[str, QuestionAnswer] | None) -> Decision:
    with _owner(ctx) as user_id:
        _check_id(decision_id)
        async with tenant_write_scope(None) as session:
            row = await session.scalar(
                sa.select(DecisionRequest)
                .where(DecisionRequest.user_id == user_id, DecisionRequest.id == decision_id)
                .with_for_update()
            )
            if row is None:
                result = await _answer_chat(session, ctx, decision_id, answers)
            else:
                if row.status != "pending":
                    raise DecisionConflict
                if answers:
                    try:
                        submitted = validate_question_answers(storage.external_decision(row).questions, answers)
                    except ValueError:
                        raise DecisionInvalid from None
                    answers = submitted
                status = "withdrawn" if answers is None else "answered" if answers else "skipped"
                stmt = (
                    sa.update(DecisionRequest)
                    .where(
                        DecisionRequest.user_id == user_id,
                        DecisionRequest.id == decision_id,
                        DecisionRequest.status == storage.PENDING,
                    )
                    .values(
                        status=status,
                        answers=answers,
                        responder=user_id,
                        answered_via="mcp" if ctx.connection_id is not None else "rest",
                        closed_at=sa.func.statement_timestamp(),
                    )
                    .returning(DecisionRequest)
                    .execution_options(populate_existing=True)
                )
                result = storage.external_decision((await session.scalars(stmt)).one())
        _record(ctx, result.status)
        if result.conversation_id is not None:
            await notify_conversation_stream_changed(result.conversation_id)
        return result


async def answer_decision(ctx: InboxContext, decision_id: str, answers: dict[str, QuestionAnswer]) -> Decision:
    """An explicit empty answer map skips the decision."""
    try:
        payload = AnswerDecision(answers=answers)
    except ValidationError:
        raise DecisionInvalid from None
    return await _close(ctx, decision_id, payload.answers)


async def withdraw_decision(ctx: InboxContext, decision_id: str) -> Decision:
    return await _close(ctx, decision_id, None)
