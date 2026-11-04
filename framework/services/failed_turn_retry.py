"""Admit a deliberate retry of the caller's latest failed root chat turn (ES-443).

A retry keeps the turn's identity: the conversation, the client ``message_id``
and the persisted user message are reused, and the failed run stays failed (a
terminal run is immutable). One transaction, serialized on the conversation row,
validates the failed turn against the snapshot accepted with it, retires the
failed attempt's partial assistant output, reserves fresh sequence space and
creates the run that answers the message. The run then takes the root-turn
lease like any other chat turn.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from framework.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    ConversationPartData,
    ConversationRunData,
)
from framework.database.connection import get_async_session, get_database
from framework.database.migration_models import ConversationPart, ConversationRun
from framework.services.agent_chat_runtime import ACCEPTED_REQUEST_METADATA_KEY, start_conversation_run
from framework.services.conversation_service import ConversationService
from framework.utils.conversation_stream_notifications import notify_conversation_stream_changed
from framework.utils.datetime_utils import utc_now_naive

_REQUEST_PART_TYPES = ("tool_request", "sub_agent_request")
_RESPONSE_PART_TYPES = ("tool_response", "sub_agent_response")
_PARTIAL_ROOT_OUTPUT_PART_TYPES = (AGENT_TEXT_PART_TYPE, AGENT_REASONING_PART_TYPE)


class FailedTurnRetryRefused(Exception):
    """The turn cannot be retried as requested. ``reason`` is the wire code."""

    def __init__(self, reason: str, *, run_id: str | None = None, root_call_id: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.run_id = run_id
        self.root_call_id = root_call_id


class FailedTurnRetryInFlight(FailedTurnRetryRefused):
    """Another run on the conversation is still in flight."""

    def __init__(self, *, run_id: str, root_call_id: str | None) -> None:
        super().__init__("turn_in_flight", run_id=run_id, root_call_id=root_call_id)


class FailedTurnRetryInputChanged(FailedTurnRetryRefused):
    """The retry's execution fields differ from the snapshot accepted with the failed turn."""

    def __init__(self, *, run_id: str, root_call_id: str | None, fields: list[str]) -> None:
        super().__init__("accepted_input_changed", run_id=run_id, root_call_id=root_call_id)
        self.fields = fields


@dataclass(frozen=True, slots=True)
class FailedTurnRetryAdmission:
    run_id: str
    retry_of_run_id: str
    user_seq: int
    user_started_at: datetime | None
    initial_seq: int


def changed_accepted_fields(accepted: dict[str, Any], requested: dict[str, Any]) -> list[str]:
    """Top-level request fields whose values differ between the two snapshots."""
    return sorted(key for key in accepted.keys() | requested.keys() if accepted.get(key) != requested.get(key))


async def admit_failed_turn_retry(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    user_id: str,
    agent_id: str,
    stream: bool,
    origin_type: str,
    client_call_id: str | None,
    accepted_request: dict[str, Any],
) -> FailedTurnRetryAdmission:
    """Validate the failed turn and create the run that retries it, in one transaction.

    Raises ``FailedTurnRetryRefused`` (or a subclass) without writing anything
    when the turn is not the caller's latest failed root turn, its accepted
    input differs, or a tool it dispatched has no recorded outcome.
    """
    db = await get_database()
    async with get_async_session() as session, session.begin():
        conversation_metadata = await _lock_conversation(session, conversation_id)
        failed = await _latest_run_for_message(session, conversation_id, message_id)
        await _require_retryable(session, failed, conversation_id, message_id, user_id, accepted_request)
        user_part = await _require_original_user_part(session, failed, conversation_id, message_id, accepted_request)
        retired = await _retire_partial_root_output(
            session,
            conversation_id,
            message_id,
            user_seq=int(user_part.seq),
            conversation_metadata=conversation_metadata,
        )
        initial_seq = await db.reserve_conversation_part_seq_block(
            conversation_id, ConversationService.DEFAULT_SEQ_BLOCK_SIZE, session=session
        )
        run_id = await start_conversation_run(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=root_call_id,
            user_id=user_id,
            agent_id=agent_id,
            stream=stream,
            origin_type=origin_type,
            execution_kind="foreground",
            client_call_id=client_call_id,
            accepted_request=accepted_request,
            retry_of_run_id=failed.id,
            session=session,
        )
    await notify_conversation_stream_changed(conversation_id)
    if retired:
        await ConversationService._supersede_replaced_part_artifacts(
            conversation_id, {part_id for part_id, _ in retired}, {call_id for _, call_id in retired if call_id}
        )
    return FailedTurnRetryAdmission(
        run_id=run_id,
        retry_of_run_id=failed.id,
        user_seq=int(user_part.seq),
        user_started_at=user_part.started_at,
        initial_seq=initial_seq,
    )


async def check_failed_turn_retry(
    *,
    conversation_id: str,
    message_id: str,
    user_id: str,
    accepted_request: dict[str, Any],
) -> None:
    """Refuse a retry before its response is accepted, with the admission's own rules.

    Advisory and read-only: ``admit_failed_turn_retry`` re-validates under the
    conversation lock, so a concurrent change between the two is still refused.
    """
    async with get_async_session() as session, session.begin():
        failed = await _latest_run_for_message(session, conversation_id, message_id)
        await _require_retryable(session, failed, conversation_id, message_id, user_id, accepted_request)
        await _require_original_user_part(session, failed, conversation_id, message_id, accepted_request)


async def _lock_conversation(session: AsyncSession, conversation_id: str) -> dict[str, Any]:
    """Serialize with other retries, regenerates and seq reservations on this conversation."""
    row = (
        await session.execute(
            sa.text("SELECT extra_metadata FROM conversations WHERE id = :conversation_id FOR UPDATE"),
            {"conversation_id": conversation_id},
        )
    ).first()
    if row is None:
        raise FailedTurnRetryRefused("accepted_turn_missing")
    if row.extra_metadata is None:
        return {}
    if not isinstance(row.extra_metadata, dict):
        raise ValueError(f"Conversation {conversation_id} metadata is not an object")
    return row.extra_metadata


async def _latest_run_for_message(session: AsyncSession, conversation_id: str, message_id: str) -> ConversationRunData:
    failed = await session.scalar(
        sa.select(ConversationRun)
        .where(ConversationRun.conversation_id == conversation_id, ConversationRun.message_id == message_id)
        .order_by(ConversationRun.started_at.desc(), ConversationRun.id.desc())
        .limit(1)
    )
    if failed is None:
        raise FailedTurnRetryRefused("accepted_turn_missing")
    return (await get_database())._conversation_run_to_data(failed)


async def _require_retryable(
    session: AsyncSession,
    failed: ConversationRunData,
    conversation_id: str,
    message_id: str,
    user_id: str,
    accepted_request: dict[str, Any],
) -> None:
    run_ref = {"run_id": failed.id, "root_call_id": failed.root_call_id}
    in_flight = (
        await session.execute(
            sa.select(ConversationRun.id, ConversationRun.root_call_id)
            .where(
                ConversationRun.conversation_id == conversation_id,
                ConversationRun.status.in_(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
            )
            .order_by(ConversationRun.started_at.desc())
            .limit(1)
        )
    ).first()
    if in_flight is not None:
        raise FailedTurnRetryInFlight(run_id=in_flight.id, root_call_id=in_flight.root_call_id)
    if failed.user_id != user_id:
        raise FailedTurnRetryRefused("not_callers_turn", **run_ref)
    if failed.status != "failed":
        raise FailedTurnRetryRefused("turn_not_failed", **run_ref)
    later_run = await session.scalar(
        sa.select(ConversationRun.id)
        .where(
            ConversationRun.conversation_id == conversation_id,
            ConversationRun.id != failed.id,
            ConversationRun.started_at > failed.started_at,
        )
        .limit(1)
    )
    if later_run is not None:
        raise FailedTurnRetryRefused("turn_superseded", **run_ref)
    snapshot = failed.metadata.get(ACCEPTED_REQUEST_METADATA_KEY)
    if not isinstance(snapshot, dict):
        raise FailedTurnRetryRefused("accepted_input_unavailable", **run_ref)
    changed = changed_accepted_fields(snapshot, accepted_request)
    if changed:
        raise FailedTurnRetryInputChanged(fields=changed, **run_ref)
    if await _has_uncertain_tool_action(session, conversation_id, message_id):
        raise FailedTurnRetryRefused("uncertain_tool_action", **run_ref)


async def _has_uncertain_tool_action(session: AsyncSession, conversation_id: str, message_id: str) -> bool:
    """A dispatched tool or sub-agent of this message's attempts with no completed result.

    A durable request row is the dispatch boundary: without a completed paired
    result, even a failed or cancelled response cannot prove the action had no
    effect, so repeating the turn could repeat it.
    """
    request = aliased(ConversationPart)
    response = aliased(ConversationPart)
    attempt_roots = sa.select(ConversationRun.root_call_id).where(
        ConversationRun.conversation_id == conversation_id,
        ConversationRun.message_id == message_id,
        ConversationRun.root_call_id.is_not(None),
    )
    uncertain = await session.scalar(
        sa.select(request.id)
        .where(
            request.conversation_id == conversation_id,
            request.root_call_id.in_(attempt_roots),
            request.part_type.in_(_REQUEST_PART_TYPES),
            request.replaced_at.is_(None),
            ~sa.exists().where(
                response.conversation_id == conversation_id,
                response.call_id == request.call_id,
                response.root_call_id == request.root_call_id,
                response.part_type.in_(_RESPONSE_PART_TYPES),
                response.status == "completed",
                response.replaced_at.is_(None),
            ),
        )
        .limit(1)
    )
    return uncertain is not None


async def _require_original_user_part(
    session: AsyncSession,
    failed: ConversationRunData,
    conversation_id: str,
    message_id: str,
    accepted_request: dict[str, Any],
) -> ConversationPartData:
    run_ref = {"run_id": failed.id, "root_call_id": failed.root_call_id}
    user_part = await session.scalar(
        sa.select(ConversationPart).where(
            ConversationPart.id == message_id, ConversationPart.conversation_id == conversation_id
        )
    )
    if user_part is None:
        raise FailedTurnRetryRefused("accepted_user_part_unavailable", **run_ref)
    part = (await get_database())._conversation_part_to_data(user_part)
    if (
        part.part_type != "user"
        or part.parent_call_id is not None
        or part.replaced_at is not None
        or part.content != accepted_request["message"]
    ):
        raise FailedTurnRetryRefused("accepted_user_part_unavailable", **run_ref)
    later_user = await session.scalar(
        sa.select(ConversationPart.id)
        .where(
            ConversationPart.conversation_id == conversation_id,
            ConversationPart.part_type == "user",
            ConversationPart.parent_call_id.is_(None),
            ConversationPart.replaced_at.is_(None),
            ConversationPart.seq > part.seq,
        )
        .limit(1)
    )
    if later_user is not None:
        raise FailedTurnRetryRefused("turn_superseded", **run_ref)
    return part


async def _retire_partial_root_output(
    session: AsyncSession,
    conversation_id: str,
    message_id: str,
    *,
    user_seq: int,
    conversation_metadata: dict[str, Any],
) -> list[tuple[str, str | None]]:
    """Replace the failed attempts' root assistant text/reasoning; keep completed tool exchanges.

    Completed tool request/result pairs are durable outcomes the retry must see
    (repeating them could repeat their effects). The provider response chain and
    any memory checkpoint covering the turn point at the retired output, so they
    are cleared in the same transaction.
    """
    now = utc_now_naive()
    attempt_roots = sa.select(ConversationRun.root_call_id).where(
        ConversationRun.conversation_id == conversation_id,
        ConversationRun.message_id == message_id,
        ConversationRun.status == "failed",
        ConversationRun.root_call_id.is_not(None),
    )
    retired = [
        (str(row.id), str(row.call_id) if row.call_id is not None else None)
        for row in await session.execute(
            sa.update(ConversationPart)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.root_call_id.in_(attempt_roots),
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.part_type.in_(_PARTIAL_ROOT_OUTPUT_PART_TYPES),
                ConversationPart.replaced_at.is_(None),
            )
            .values(replaced_at=now)
            .returning(ConversationPart.id, ConversationPart.call_id)
            .execution_options(synchronize_session=False)
        )
    ]
    cleared_keys = [
        ConversationService.LAST_RESPONSE_ID_METADATA_KEY,
        ConversationService.SCOPED_MEMORY_CHECKPOINTS_METADATA_KEY,
    ]
    checkpoint = conversation_metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
    covered_until = checkpoint.get("covered_until_seq") if isinstance(checkpoint, dict) else None
    if isinstance(covered_until, int) and covered_until >= user_seq:
        cleared_keys.append(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
    params: dict[str, Any] = {"now": now, "conversation_id": conversation_id}
    metadata_expr = "extra_metadata::jsonb"
    for index, key in enumerate(cleared_keys):
        params[f"key_{index}"] = key
        metadata_expr = f"({metadata_expr} - :key_{index})"
    await session.execute(
        sa.text(
            f"""
            UPDATE conversations
               SET extra_metadata = ({metadata_expr})::json,
                   replay_version = replay_version + 1,
                   append_seq = append_seq + 1,
                   structural_version = structural_version + 1,
                   updated_at = :now
             WHERE id = :conversation_id
            """  # noqa: S608 - only bound key placeholders are interpolated
        ),
        params,
    )
    return retired
