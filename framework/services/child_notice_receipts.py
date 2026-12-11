"""Root child-notice receipts and their seq-based consumption.

A receipt is the hidden root user part that carries a background completion or
a child message to the root agent. Its seq stays in the conversation's
``unconsumed_receipt_seqs`` until a root run that completes successfully had
that seq in its input history. Unconsumed receipts are pinned verbatim through
compaction, so delivery never depends on the summarizer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from framework.agents.message_seq import message_seq
from framework.database._grants_mixin import _GrantsMixin
from framework.database.base import ConversationPartData
from framework.database.migration_models import BatchJob, Conversation, ConversationPart, ConversationRun
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.json_types import JsonObject

if TYPE_CHECKING:
    from framework.execution.root_turn_authority import RootTurnLease

CHILD_NOTICE_RECEIPT_KEY = "child_notice_receipt"
UNCONSUMED_RECEIPT_SEQS_KEY = "unconsumed_receipt_seqs"


def is_root_receipt(*, part_type: str, parent_call_id: str | None, extra_metadata: Mapping[str, Any] | None) -> bool:
    return (
        part_type == "user"
        and parent_call_id is None
        and extra_metadata is not None
        and extra_metadata.get(CHILD_NOTICE_RECEIPT_KEY) is True
    )


def unconsumed_receipt_seqs(conversation_metadata: Mapping[str, Any]) -> frozenset[int]:
    """Read the pending set; conversations persisted before receipts have none."""
    raw = conversation_metadata.get(UNCONSUMED_RECEIPT_SEQS_KEY)
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or any(type(seq) is not int or seq < 0 for seq in raw):
        raise ValueError("unconsumed_receipt_seqs must be a list of non-negative integers")
    return frozenset(raw)


# Appends inside the receipt insert's own conversation UPDATE, so a receipt never
# exists without its pending entry.
REGISTER_RECEIPT_SQL = (
    "extra_metadata = jsonb_set(extra_metadata, '{" + UNCONSUMED_RECEIPT_SEQS_KEY + "}', "
    "COALESCE(extra_metadata->'"
    + UNCONSUMED_RECEIPT_SEQS_KEY
    + "', '[]'::jsonb) || to_jsonb(CAST(:receipt_seq AS int)))"
)


def _bound_root_turn() -> RootTurnLease | None:
    """The bound root-turn lease, looked up at call time."""
    from framework.execution.root_turn_authority import (  # noqa: PLC0415  # LAYER-1: cycle, database.connection reaches this module
        current_root_turn,
    )

    return current_root_turn()


def child_notice_metadata(*, trigger_type: str, trigger_display: str, source: Mapping[str, Any]) -> JsonObject:
    """The immutable provenance shared by ordinary and active-turn receipt delivery."""
    return {
        "ui_hidden": True,
        "trigger_type": trigger_type,
        "trigger_display": trigger_display,
        **source,
        CHILD_NOTICE_RECEIPT_KEY: True,
    }


def attach_child_notice_result(message: JsonObject, part: Any) -> None:
    """Project only a canonical persisted root receipt, never client message metadata."""
    from framework.models.child_notice import (  # noqa: PLC0415  # LAYER-1: cycle with child_notice
        CHILD_NOTICE_RESULT_KEY,
        ChildNoticeResult,
    )

    if part.extra_metadata is None or CHILD_NOTICE_RESULT_KEY not in part.extra_metadata:
        return
    if is_root_receipt(
        part_type=part.part_type, parent_call_id=part.parent_call_id, extra_metadata=part.extra_metadata
    ):
        from framework.batch.background_follow_up import (  # noqa: PLC0415  # LAYER-1: cycle with background_follow_up
            background_follow_up_call_id,
            background_follow_up_seed_part_id,
        )

        task_id = part.extra_metadata["task_id"]
        recipient_task_id = part.extra_metadata.get("recipient_task_id", task_id)
        result = ChildNoticeResult.model_validate(part.extra_metadata[CHILD_NOTICE_RESULT_KEY])
        if (
            part.id != background_follow_up_seed_part_id(task_id)
            or part.root_call_id != background_follow_up_call_id(task_id)
            or result.tool_call_id != part.extra_metadata["child_call_id"]
            or result.task_id not in (None, recipient_task_id)
        ):
            raise ValueError("Child notice result requires its canonical persisted source identity")
        message[CHILD_NOTICE_RESULT_KEY] = result.model_copy(update={"task_id": recipient_task_id})


async def _upgrade_pre_receipt_completion_seed(
    session: AsyncSession,
    *,
    existing: ConversationPartData,
    conversation_id: str,
    part_id: str,
    root_call_id: str,
    content: str,
    metadata: dict[str, Any],
) -> ConversationPartData | None:
    """Upgrade only the deterministic seed emitted by the pre-receipt completion producer."""
    from framework.batch.background_follow_up import (  # noqa: PLC0415  # LAYER-1: cycle with background_follow_up
        background_follow_up_call_id,
        background_follow_up_seed_part_id,
    )
    from framework.database.connection import get_database  # noqa: PLC0415  # LAYER-1: cycle with database.connection

    task_id = metadata.get("task_id")
    legacy_metadata = {key: metadata[key] for key in ("ui_hidden", "trigger_type", "trigger_display")}
    if (
        not isinstance(task_id, str)
        or not task_id
        or part_id != background_follow_up_seed_part_id(task_id)
        or root_call_id != background_follow_up_call_id(task_id)
        or metadata["trigger_type"] not in {"background_tool", "background_sub_agent"}
        or existing.extra_metadata.get("ui_hidden") is not True
        or existing.extra_metadata != legacy_metadata
    ):
        return None
    # All part mutations take the conversation lock first. Re-read afterward:
    # a public edit/replacement may have committed while this writer waited.
    await session.execute(sa.select(Conversation.id).where(Conversation.id == conversation_id).with_for_update())
    db = await get_database()
    current = await db.get_conversation_part(part_id, session=session)
    if (
        current is None
        or current.conversation_id != conversation_id
        or current.replaced_at is not None
        or current.part_type != "user"
        or current.parent_call_id is not None
        or current.call_id is not None
        or current.root_call_id != root_call_id
        or current.extra_metadata != legacy_metadata
    ):
        raise ValueError("Legacy completion seed changed before its receipt upgrade")
    answered = await session.scalar(
        sa.select(
            sa.exists().where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.root_call_id == root_call_id,
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.part_type == "agent_text",
                ConversationPart.replaced_at.is_(None),
                ConversationPart.seq > current.seq,
                ConversationPart.extra_metadata.contains({"final_response": True}),
                sa.or_(
                    ConversationPart.status == "completed",
                    sa.and_(ConversationPart.status.is_(None), ConversationPart.completed_at.is_not(None)),
                ),
            )
        )
    )
    upgraded = await db.update_conversation_part(
        part_id, {"content": content, "extra_metadata": metadata}, session=session
    )
    if upgraded is None:
        raise ValueError("Legacy completion seed disappeared during its receipt upgrade")
    if not answered:
        await session.execute(
            sa.text(
                "UPDATE conversations SET " + REGISTER_RECEIPT_SQL + " WHERE id=:conversation_id"  # noqa: S608  # QRY-5[module-constant]: REGISTER_RECEIPT_SQL is a module constant over UNCONSUMED_RECEIPT_SEQS_KEY; seq bound
            ),
            {"conversation_id": conversation_id, "receipt_seq": current.seq},
        )
    return upgraded


async def persist_child_notice_in_session(
    session: AsyncSession,
    *,
    conversation_id: str,
    part_id: str,
    root_call_id: str,
    content: str,
    metadata: JsonObject,
    upgrade_pre_receipt_completion: bool = False,
) -> ConversationPartData:
    """Commit a validated notice before its background turn can acquire the root.

    The caller owns source/claim validation in this transaction. A retry uses
    the exact saved receipt; it never replaces evidence or registers it twice.
    Only a completion caller that validated its source may enable the exact
    pre-receipt seed upgrade; ordinary messages never use that transition.
    """
    from framework.database.connection import get_database  # noqa: PLC0415  # LAYER-1: cycle with database.connection

    db = await get_database()
    existing = await db.get_conversation_part(part_id, session=session)
    if existing is not None:
        if upgrade_pre_receipt_completion:
            upgraded = await _upgrade_pre_receipt_completion_seed(
                session,
                existing=existing,
                conversation_id=conversation_id,
                part_id=part_id,
                root_call_id=root_call_id,
                content=content,
                metadata=metadata,
            )
            if upgraded is not None:
                return upgraded
        if (
            existing.conversation_id != conversation_id
            or existing.replaced_at is not None
            or not is_root_receipt(
                part_type=existing.part_type,
                parent_call_id=existing.parent_call_id,
                extra_metadata=existing.extra_metadata,
            )
            or any(
                existing.extra_metadata.get(key) != metadata.get(key)
                for key in ("task_id", "child_call_id", "source_message_part_id")
            )
        ):
            raise ValueError("Child notice conflicts with its durable receipt identity")
        return existing
    seq = await db.reserve_conversation_part_seq_block(conversation_id, 1, session=session)
    return await db.create_conversation_part(
        ConversationPartData(
            id=part_id,
            conversation_id=conversation_id,
            part_type="user",
            seq=seq,
            content=content,
            root_call_id=root_call_id,
            extra_metadata=metadata,
            started_at=utc_now_aware(),
        ),
        session=session,
    )


def _receipt_source_conditions(
    conversation_id: str, child_message: Any, job_config: Any
) -> tuple[sa.ColumnElement[bool], sa.ColumnElement[bool]]:
    """Match a receipt to its terminal background completion or to its source child message."""
    response = aliased(ConversationPart)
    valid_result = sa.exists(
        sa.select(1).where(
            response.conversation_id == conversation_id,
            response.call_id == job_config["tool_call_id"].astext,
            response.tool_name == job_config["tool_name"].astext,
            response.parent_call_id == job_config["parent_call_id"].astext,
            response.root_call_id == job_config["root_call_id"].astext,
            response.part_type
            == sa.case(
                (BatchJob.operation == "sub_agent_async", "sub_agent_response"),
                else_="tool_response",
            ),
            response.status == BatchJob.status,
            response.replaced_at.is_(None),
        )
    )
    completion = sa.and_(
        ConversationPart.id == sa.func.concat("msg_bg_", BatchJob.id),
        ConversationPart.root_call_id == sa.func.concat("agent_bg_follow_up_", BatchJob.id),
        BatchJob.status.in_(("completed", "failed", "cancelled")),
        valid_result,
    )
    message = sa.and_(
        ConversationPart.id == sa.func.concat("msg_childmsg_", BatchJob.id, "_", child_message.seq),
        child_message.id == ConversationPart.extra_metadata["source_message_part_id"].astext,
        child_message.conversation_id == conversation_id,
        child_message.call_id == job_config["tool_call_id"].astext,
        child_message.parent_call_id == job_config["tool_call_id"].astext,
        child_message.root_call_id == job_config["root_call_id"].astext,
        child_message.part_type == "agent_text",
        child_message.extra_metadata["message_kind"].astext == "child_agent_message",
        child_message.replaced_at.is_(None),
    )
    return completion, message


async def pending_root_child_notices(
    *,
    conversation_id: str,
    agent_id: str,
    user_id: str,
    excluded_part_ids: set[str],
    input_history: Iterable[JsonObject],
    session: AsyncSession | None = None,
) -> list[ConversationPartData]:
    """Current owned receipt input for a running root; two bounded reads, never per-child I/O."""
    from framework.database.connection import (  # noqa: PLC0415  # LAYER-1: cycle, database.connection reaches this module
        tenant_write_scope,  # noqa: PLC0415  # LAYER-1: cycle with connection
    )
    from framework.services.conversation_root_turn_service import fence_current_root_turn

    lease = _bound_root_turn()
    if lease is None or lease.authority.conversation_id != conversation_id:
        return []
    child_message = aliased(ConversationPart)
    job_config = BatchJob.job_metadata["config"]
    editable_by_user = sa.or_(
        Conversation.owner_user_id == user_id,
        _GrantsMixin._conversation_grant_exists(user_id=user_id, required_access_level="editor"),
    )
    async with tenant_write_scope(session) as write_session:
        await fence_current_root_turn(write_session, conversation_id)
        metadata = await write_session.scalar(
            sa.select(Conversation.extra_metadata).where(
                Conversation.id == conversation_id,
                Conversation.agent_id == agent_id,
                Conversation.scope_partition_key.is_not_distinct_from(current_runtime_scope_partition()),
                editable_by_user,
            )
        )
        if metadata is None:
            return []
        pending = unconsumed_receipt_seqs(metadata)
        lease.unconsumed_receipt_seqs = set(pending)
        # History may have read receipts that arrived after lease acquisition.
        # Count those actual inputs against the refreshed tracker before intake.
        lease.input_receipt_seqs |= input_receipt_seqs(input_history, pending)
        unseen = pending - lease.input_receipt_seqs
        if not unseen:
            return []
        completion, message = _receipt_source_conditions(conversation_id, child_message, job_config)
        rows = await write_session.execute(
            sa.select(
                ConversationPart.id,
                ConversationPart.seq,
                ConversationPart.content,
                ConversationPart.root_call_id,
                ConversationPart.started_at,
                ConversationPart.extra_metadata,
            )
            .join(Conversation, Conversation.id == ConversationPart.conversation_id)
            .join(BatchJob, BatchJob.id == ConversationPart.extra_metadata["task_id"].astext)
            .outerjoin(
                child_message, child_message.id == ConversationPart.extra_metadata["source_message_part_id"].astext
            )
            .where(
                ConversationPart.conversation_id == conversation_id,
                Conversation.agent_id == agent_id,
                Conversation.scope_partition_key.is_not_distinct_from(current_runtime_scope_partition()),
                editable_by_user,
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.part_type == "user",
                ConversationPart.replaced_at.is_(None),
                sa.or_(ConversationPart.status.is_(None), ConversationPart.status == "completed"),
                ConversationPart.error_info.is_(None),
                ConversationPart.extra_metadata.contains({CHILD_NOTICE_RECEIPT_KEY: True}),
                ConversationPart.seq.in_(unseen),
                ConversationPart.id.not_in(excluded_part_ids),
                ConversationPart.extra_metadata["child_call_id"].astext == job_config["tool_call_id"].astext,
                BatchJob.created_by_user_id == user_id,
                BatchJob.operation.in_(("sub_agent_async", "tool_async")),
                job_config["conversation_id"].astext == conversation_id,
                sa.or_(
                    job_config["parent_call_id"].astext != job_config["root_call_id"].astext,
                    job_config["agent_id"].astext == agent_id,
                ),
                *(
                    sa.and_(
                        sa.func.jsonb_typeof(job_config[key]) == "string",
                        sa.func.btrim(job_config[key].astext) == job_config[key].astext,
                        job_config[key].astext != "",
                    )
                    for key in (
                        "agent_id",
                        "conversation_id",
                        "tool_call_id",
                        "tool_name",
                        "parent_call_id",
                        "root_call_id",
                    )
                ),
                sa.func.jsonb_typeof(ConversationPart.extra_metadata["task_id"]) == "string",
                sa.func.jsonb_typeof(ConversationPart.extra_metadata["child_call_id"]) == "string",
                sa.or_(completion, message),
                ~sa.exists(
                    sa.select(1).where(
                        ConversationRun.conversation_id == conversation_id,
                        ConversationRun.root_call_id == job_config["root_call_id"].astext,
                        ConversationRun.user_id == user_id,
                        ConversationRun.extra_metadata.contains({"background_cancelled": True}),
                    )
                ),
            )
            .order_by(sa.case((message, 0), else_=1), ConversationPart.seq)
        )
        return [
            ConversationPartData(
                id=row.id,
                conversation_id=conversation_id,
                part_type="user",
                seq=row.seq,
                content=row.content,
                root_call_id=row.root_call_id,
                started_at=row.started_at,
                extra_metadata=row.extra_metadata,
            )
            for row in rows
        ]


async def consume_receipts_in_session(session: AsyncSession, *, conversation_id: str, seqs: Iterable[int]) -> None:
    consumed = sorted(set(seqs))
    if not consumed:
        return
    await session.execute(
        sa.text(
            "UPDATE conversations SET extra_metadata = jsonb_set(extra_metadata, '{"  # noqa: S608  # QRY-5[module-constant]: only the module constant UNCONSUMED_RECEIPT_SEQS_KEY is interpolated
            + UNCONSUMED_RECEIPT_SEQS_KEY
            + "}', COALESCE((SELECT jsonb_agg(to_jsonb(seq) ORDER BY seq) FROM ("
            "SELECT CAST(value AS int) AS seq FROM jsonb_array_elements_text(extra_metadata->'"
            + UNCONSUMED_RECEIPT_SEQS_KEY
            + "')) AS pending WHERE seq <> ALL(CAST(:consumed AS int[]))), '[]'::jsonb)) "
            "WHERE id = :conversation_id AND extra_metadata ? '" + UNCONSUMED_RECEIPT_SEQS_KEY + "'"
        ),
        {"conversation_id": conversation_id, "consumed": consumed},
    )


def input_receipt_seqs(history: Iterable[JsonObject], unconsumed: frozenset[int]) -> set[int]:
    return {seq for message in history if (seq := message_seq(message)) is not None and seq in unconsumed}


def turn_input_receipts() -> frozenset[int]:
    """The receipts the bound root turn's input history included."""
    lease = _bound_root_turn()
    return frozenset(lease.input_receipt_seqs) if lease is not None else frozenset()


def note_turn_receipts_consumed(seqs: frozenset[int]) -> None:
    """Record on the bound lease that ``seqs`` were consumed by a committed settlement."""
    lease = _bound_root_turn()
    if lease is None or not seqs:
        return
    lease.unconsumed_receipt_seqs -= seqs
    lease.input_receipt_seqs -= seqs


async def consume_turn_receipts(*, session: AsyncSession | None = None) -> None:
    """Consume the bound turn's input receipts when it has no run row to finalize; call only on success.

    A caller-provided ``session`` joins the caller's open transaction; the caller calls
    ``note_turn_receipts_consumed(turn_input_receipts())`` after it commits.
    """
    from framework.database.connection import tenant_write_scope  # noqa: PLC0415  # LAYER-1: cycle with connection
    from framework.services.conversation_root_turn_service import fence_current_root_turn

    lease = _bound_root_turn()
    seqs = turn_input_receipts()
    if lease is None or not seqs:
        return
    conversation_id = lease.authority.conversation_id
    async with tenant_write_scope(session) as write_session:
        await fence_current_root_turn(write_session, conversation_id)
        await consume_receipts_in_session(write_session, conversation_id=conversation_id, seqs=seqs)
    if session is None:
        note_turn_receipts_consumed(seqs)


def record_input_receipts(conversation_id: str | None, history: Iterable[JsonObject]) -> None:
    """Note which unconsumed receipts reach the bound root turn's model input."""
    lease = _bound_root_turn()
    if lease is None or conversation_id != lease.authority.conversation_id or not lease.unconsumed_receipt_seqs:
        return
    lease.input_receipt_seqs |= input_receipt_seqs(history, frozenset(lease.unconsumed_receipt_seqs))


def pinned_receipt_seqs(conversation_id: str | None) -> frozenset[int]:
    """Receipts the bound root turn must keep verbatim through compaction."""
    lease = _bound_root_turn()
    if lease is None or conversation_id != lease.authority.conversation_id:
        return frozenset()
    return frozenset(lease.unconsumed_receipt_seqs)


__all__ = [
    "CHILD_NOTICE_RECEIPT_KEY",
    "REGISTER_RECEIPT_SQL",
    "UNCONSUMED_RECEIPT_SEQS_KEY",
    "child_notice_metadata",
    "persist_child_notice_in_session",
    "pending_root_child_notices",
    "consume_receipts_in_session",
    "consume_turn_receipts",
    "input_receipt_seqs",
    "is_root_receipt",
    "note_turn_receipts_consumed",
    "pinned_receipt_seqs",
    "record_input_receipts",
    "turn_input_receipts",
    "unconsumed_receipt_seqs",
]
