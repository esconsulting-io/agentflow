"""Conversation part reads and writes within the caller's session."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import datetime
from inspect import isawaitable
from typing import Any, cast as typing_cast

from sqlalchemy import (
    Select,
    and_,
    bindparam,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import response_write_fences
from agentflow_core.database.base import (
    CONVERSATION_PART_STATUSES,
    SYSTEM_EVENT_PART_TYPE,
    TRACE_PHASE_PART_TYPES,
    ConversationPartData,
    ConversationPartFeedback,
    ConversationPartStatus,
    ConversationPartType,
    is_user_visible_part,
)
from agentflow_core.database.child_notice_receipts import REGISTER_RECEIPT_SQL, is_root_receipt
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    ConversationPart,
    active_parts_filter,
)
from agentflow_core.database.row_mapping import FIELD_TO_COLUMN
from agentflow_core.exceptions import OptimisticLockError
from agentflow_core.execution_contract import (
    ERROR_CLASSIFICATION_KEYS,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.trace_payloads import (
    TracePhasePayloadWrite,
    decode_trace_phase_payload,
    encode_trace_phase_payload,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.workflow_output import WORKFLOW_OUTPUT_METADATA_KEY

logger = get_logger()


def conversation_part_update_value(key: str, value: Any) -> Any:
    if key in {"display_metadata", "extra_metadata"} and not isinstance(value, dict):
        raise ValueError(f"Conversation part {key} must be a JSON object")
    if key in {"completed_at", "started_at"} and value is not None and not isinstance(value, datetime):
        raise ValueError(f"Conversation part {key} must be a datetime")
    if key == "seq" and type(value) is not int:
        raise ValueError("Conversation part seq must be an int")
    if key == "duration_ms" and value is not None and type(value) is not int:
        raise ValueError("Conversation part duration_ms must be an int")
    if key == "status" and value is not None and value not in CONVERSATION_PART_STATUSES:
        raise ValueError(f"Unsupported conversation part status: {value!r}")
    return value


async def upsert_system_event_parts(
    session: AsyncSession,
    *,
    conversation_id: str,
    system_events: Sequence[JsonObject],
) -> None:
    for event_payload in system_events:
        part_id = event_payload.get("part_id")
        content = event_payload.get("content")
        extra_metadata = event_payload.get("extra_metadata")
        if not isinstance(part_id, str) or not part_id:
            raise ValueError("Artifact system event payload requires non-empty part_id")
        if not isinstance(content, str):
            raise ValueError("Artifact system event payload requires string content")
        if not isinstance(extra_metadata, dict):
            raise ValueError("Artifact system event payload requires object extra_metadata")

        now = utc_now_aware()
        db_part = await session.get(ConversationPart, part_id)
        if db_part is not None:
            db_part_conversation_id = typing_cast(str, db_part.conversation_id)
            db_part_type = typing_cast(str, db_part.part_type)
            if db_part_conversation_id != conversation_id:
                raise ValueError(
                    f"System event part {part_id} belongs to conversation {db_part_conversation_id}, "
                    f"not {conversation_id}"
                )
            if db_part_type != SYSTEM_EVENT_PART_TYPE:
                raise ValueError(f"Conversation part {part_id} is not a system_event part")
            current_content = typing_cast(str | None, db_part.content)
            current_extra_metadata = typing_cast(dict[str, Any] | None, db_part.extra_metadata)
            if current_content == content and current_extra_metadata == extra_metadata:
                continue
            db_part.content = content
            db_part.extra_metadata = extra_metadata
            db_part.completed_at = now
            await session.execute(
                text(
                    "UPDATE conversations "
                    "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
                    "    replay_version = replay_version + 1, "
                    "    structural_version = structural_version + 1 "
                    "WHERE id = :conversation_id"
                ),
                {"now": now, "conversation_id": conversation_id},
            )
            continue

        reserved_seq = await reserve_conversation_part_seq_block_in_session(
            session,
            conversation_id=conversation_id,
            block_size=1,
        )

        upsert_stmt = (
            pg_insert(ConversationPart)
            .values(
                id=part_id,
                conversation_id=conversation_id,
                part_type=SYSTEM_EVENT_PART_TYPE,
                seq=reserved_seq,
                content=content,
                extra_metadata=extra_metadata,
                started_at=now,
                completed_at=now,
            )
            .on_conflict_do_update(
                index_elements=[ConversationPart.id],
                set_={
                    "content": content,
                    "extra_metadata": extra_metadata,
                    "completed_at": now,
                },
                where=and_(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.part_type == SYSTEM_EVENT_PART_TYPE,
                ),
            )
            .returning(ConversationPart.id)
        )
        upsert_result = await session.execute(upsert_stmt)
        if upsert_result.first() is None:
            db_part = await session.get(ConversationPart, part_id)
            if db_part is None:
                raise ValueError(f"System event part {part_id} could not be upserted")
            db_part_conversation_id = typing_cast(str, db_part.conversation_id)
            if db_part_conversation_id != conversation_id:
                raise ValueError(
                    f"System event part {part_id} belongs to conversation {db_part_conversation_id}, "
                    f"not {conversation_id}"
                )
            raise ValueError(f"Conversation part {part_id} is not a system_event part")

        structural_clause = (
            ", structural_version = structural_version + 1"
            if extra_metadata.get("trigger_type") == "history_compaction"
            else ""
        )
        await session.execute(
            text(
                "UPDATE conversations "  # noqa: S608  # QRY-5[literal-fragment]: structural_clause is '' or the literal structural_version bump
                "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
                "    replay_version = replay_version + 1, "
                "    append_seq = append_seq + 1"
                f"{structural_clause} "
                "WHERE id = :conversation_id"
            ),
            {"now": now, "conversation_id": conversation_id},
        )


# Operational metadata: row bookkeeping the LLM never sees when history is
# replayed. Everything NOT listed here is assumed replay-visible, so a key
# this module has never heard of costs a snapshot rebuild rather than
# serving history the model has already outgrown. An allowlist of
# replay-visible keys had the failure the other way round: whoever adds the
# next replayed sidecar has no reason to visit this file, and their key
# would silently be classified invisible.
#
# Only the two update paths that pass ``bump_structural_version=False``
# (``checkpoint_assistant_message_state`` and ``complete_execution_part``)
# consult this, so the list covers exactly the keys those writes carry.
_NON_REPLAY_METADATA_KEYS = frozenset(
    {
        # Durable streaming checkpoint state (ExecutionService).
        "content_type",
        "stream_state",
        "partial",
        "trace_transcript",
        "trace_phase_name",
        # Failure classification for the error UI.
        "is_error",
        "error_type",
        "error_message",
        "error_info",
        *ERROR_CLASSIFICATION_KEYS,
        # Final-turn markers read by the timeline and workflow output, not
        # by the history rebuilder.
        "final_response",
        WORKFLOW_OUTPUT_METADATA_KEY,
        "truncated",
        # Execution timing and outcome bookkeeping.
        "queued_at",
        "queued_ms",
        "approval_requested_at",
        "approval_wait_ms",
        "tool_timing_ms",
        "completed_at_source",
        "terminal_outcome",
        "cancelled",
        # The models and reasoning effort a tool call's own LLM requests ran with.
        "models_used",
        "primary_reasoning_effort",
        # The model and reasoning effort a sub-agent call was asked to use, shown beside what ran.
        "requested_model",
        "requested_reasoning_effort",
    }
)
_CANONICAL_REPLAY_COLUMNS = frozenset(
    {
        "part_type",
        "seq",
        "content",
        "enrichment_data",
        "call_id",
        "parent_call_id",
        "root_call_id",
        "tool_name",
        "input_data",
        "output_data",
        "error_info",
        "extra_metadata",
        "started_at",
        "replaced_at",
    }
)


def apply_part_updates(row: ConversationPart, updates: Mapping[str, object]) -> bool:
    """Apply validated updates and report whether replay-visible state changed."""
    canonical_replay_change = False
    for key, value in updates.items():
        column = FIELD_TO_COLUMN.get(key, key)
        if not hasattr(row, column):
            raise ValueError(f"Unknown conversation part update field {key!r}")
        update_value = conversation_part_update_value(column, value)
        current_value = getattr(row, column)
        if column == "extra_metadata":
            current_value = replay_metadata(current_value)
            replay_value = replay_metadata(update_value)
        else:
            replay_value = update_value
        if column in _CANONICAL_REPLAY_COLUMNS and current_value != replay_value:
            canonical_replay_change = True
        setattr(row, column, update_value)
    return canonical_replay_change


def replay_metadata(value: Any) -> JsonObject:
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if key not in _NON_REPLAY_METADATA_KEYS}


def part_is_structural_history_write(part: ConversationPartData) -> bool:
    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    return metadata.get("trigger_type") == "history_compaction"


def conversation_part_model_from_data(part: ConversationPartData) -> ConversationPart:
    return ConversationPart(
        id=part.id,
        conversation_id=part.conversation_id,
        part_type=part.part_type,
        seq=part.seq,
        content=part.content,
        enrichment_data=part.enrichment_data,
        call_id=part.call_id,
        parent_call_id=part.parent_call_id,
        root_call_id=part.root_call_id,
        tool_name=part.tool_name,
        input_data=part.input_data,
        output_data=part.output_data,
        error_info=part.error_info,
        status=part.status,
        started_at=part.started_at or utc_now_aware(),
        completed_at=part.completed_at,
        duration_ms=part.duration_ms,
        display_metadata=part.display_metadata,
        extra_metadata=part.extra_metadata,
        feedback=part.feedback,
        feedback_updated_at=part.feedback_updated_at,
    )


async def bump_conversation_activity_for_part(session: AsyncSession, part: ConversationPartData) -> None:
    is_visible = is_user_visible_part(
        part.part_type,
        parent_call_id=part.parent_call_id,
        extra_metadata=part.extra_metadata,
    )
    structural_clause = (
        ", structural_version = structural_version + 1" if part_is_structural_history_write(part) else ""
    )
    params: dict[str, Any] = {}
    if is_root_receipt(
        part_type=part.part_type, parent_call_id=part.parent_call_id, extra_metadata=part.extra_metadata
    ):
        if type(part.seq) is not int:
            raise ValueError("A child-notice receipt requires its seq")
        structural_clause += f", {REGISTER_RECEIPT_SQL}"
        params["receipt_seq"] = part.seq
    # ``GREATEST`` clamps both timestamps monotonically — two concurrent
    # inserts that capture ``now`` in Python may commit in the opposite
    # order, and a naked SET would let the later commit drag
    # ``last_message_at`` / ``updated_at`` backwards. ``COALESCE`` covers
    # the row-with-NULL case (no prior bump) so the first writer wins.
    await session.execute(
        text(
            "UPDATE conversations "  # noqa: S608  # QRY-5[literal-fragment]: structural_clause is '' or the literal structural_version bump; values are binds
            "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
            "    last_message_at = CASE "
            "        WHEN :is_visible "
            "        THEN GREATEST(COALESCE(last_message_at, 'epoch'::timestamptz), :now) "
            "        ELSE last_message_at "
            "    END, "
            "    replay_version = replay_version + 1, "
            "    append_seq = append_seq + 1"
            f"{structural_clause} "
            "WHERE id = :conversation_id"
        ),
        {
            "now": utc_now_aware(),
            "is_visible": is_visible,
            "conversation_id": part.conversation_id,
            **params,
        },
    )


async def bump_conversation_activity_for_artifact(session: AsyncSession, conversation_id: str) -> None:
    """Update required stream/replay cursors in the artifact writer's transaction."""
    await execute_artifact_conversation_activity_bump(session, conversation_id)


async def upsert_trace_phase_payloads_in_session(
    session: AsyncSession,
    payloads: Sequence[TracePhasePayloadWrite],
) -> list[str]:
    """Upsert payload links/blobs inside a transaction savepoint."""
    # Keep a trace event's sidecar rows all-or-nothing while preserving the caller's surrounding transaction.
    changed = []
    async with session.begin_nested():
        for payload in payloads:
            if await upsert_trace_phase_payload_in_session(session, payload):
                changed.append(payload.part_id)
    return changed


async def upsert_trace_phase_payload_in_session(
    session: AsyncSession,
    payload: TracePhasePayloadWrite,
) -> bool:
    if not isinstance(payload.part_id, str) or not payload.part_id:
        raise ValueError("trace phase payload part_id must be a non-empty string")
    if not isinstance(payload.payload, dict):
        raise ValueError("trace phase payload must be a JSON object")

    try:
        encoded = encode_trace_phase_payload(payload.payload)
    except (OSError, TypeError, ValueError) as exc:
        logger.error(
            "Failed to encode trace phase payload",
            event="trace_phase_payload.encode_failed",
            data={"part_id": payload.part_id, "error_type": type(exc).__name__},
        )
        raise ValueError("trace phase payload must be JSON-serializable") from exc

    insert_result = await session.execute(
        text(
            "INSERT INTO agent_lab_trace_phase_blobs (hash, content, byte_size) "
            "VALUES (:hash, :content, :byte_size) "
            "ON CONFLICT (hash) DO NOTHING "
            "RETURNING hash"
        ),
        {
            "hash": encoded.content_hash,
            "content": encoded.compressed_content,
            "byte_size": encoded.byte_size,
        },
    )
    if insert_result.scalar_one_or_none() is None:
        existing_result = await session.execute(
            text("SELECT content, byte_size FROM agent_lab_trace_phase_blobs WHERE hash = :hash"),
            {"hash": encoded.content_hash},
        )
        existing = existing_result.mappings().one()
        if bytes(existing["content"]) != encoded.compressed_content or int(existing["byte_size"]) != encoded.byte_size:
            raise ValueError("trace phase payload hash collision detected")

    params: dict[str, Any] = {
        "part_id": payload.part_id,
        "content_hash": encoded.content_hash,
        "created_at": payload.created_at,
    }
    if payload.created_at is not None:
        link_result = await session.execute(
            text(
                "INSERT INTO agent_lab_trace_phase_payloads (part_id, content_hash, created_at) "
                "VALUES (:part_id, :content_hash, :created_at) "
                "ON CONFLICT (part_id) DO UPDATE SET "
                "content_hash = EXCLUDED.content_hash, created_at = EXCLUDED.created_at "
                "WHERE ROW(agent_lab_trace_phase_payloads.content_hash, agent_lab_trace_phase_payloads.created_at) "
                "IS DISTINCT FROM ROW(EXCLUDED.content_hash, EXCLUDED.created_at) RETURNING part_id"
            ),
            params,
        )
    else:
        link_result = await session.execute(
            text(
                "INSERT INTO agent_lab_trace_phase_payloads (part_id, content_hash) "
                "VALUES (:part_id, :content_hash) "
                "ON CONFLICT (part_id) DO UPDATE SET content_hash = EXCLUDED.content_hash "
                "WHERE agent_lab_trace_phase_payloads.content_hash IS DISTINCT FROM EXCLUDED.content_hash "
                "RETURNING part_id"
            ),
            params,
        )

    return link_result.scalar_one_or_none() is not None


async def get_trace_phase_payload_rows(
    session: AsyncSession,
    parts: Sequence[ConversationPart | ConversationPartData],
) -> Sequence[RowMapping]:
    phase_part_ids = [part.id for part in parts if part.part_type in TRACE_PHASE_PART_TYPES]
    if not phase_part_ids:
        return []

    result = await session.execute(
        text(
            "SELECT p.part_id, p.content_hash, b.content "
            "FROM agent_lab_trace_phase_payloads p "
            "JOIN agent_lab_trace_phase_blobs b ON b.hash = p.content_hash "
            "WHERE p.part_id IN :part_ids"
        ).bindparams(bindparam("part_ids", expanding=True)),
        {"part_ids": phase_part_ids},
    )

    return result.mappings().all()


async def hydrate_trace_phase_payloads(
    session: AsyncSession,
    parts: list[ConversationPartData],
) -> list[ConversationPartData]:
    rows = await get_trace_phase_payload_rows(session, parts)
    return decode_trace_phase_payload_rows(parts, rows)


def decode_trace_phase_payload_rows(
    parts: list[ConversationPartData],
    rows: Sequence[RowMapping],
) -> list[ConversationPartData]:
    payloads_by_part_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        part_id = str(row["part_id"])
        try:
            payloads_by_part_id[part_id] = decode_trace_phase_payload(
                bytes(row["content"]),
                bytes(row["content_hash"]),
            )
        except (OSError, ValueError, TypeError) as exc:
            logger.warning(
                "Failed to hydrate compressed trace phase payload",
                event="trace_phase_payload.hydrate_failed",
                data={"part_id": part_id, "error_type": type(exc).__name__},
            )

    if not payloads_by_part_id:
        return parts

    hydrated_parts: list[ConversationPartData] = []
    for part in parts:
        payload = payloads_by_part_id.get(part.id)
        if payload is None:
            hydrated_parts.append(part)
            continue

        updates: dict[str, Any] = {}
        for field_name in ("input_data", "output_data", "error_info"):
            if field_name not in payload:
                continue
            value = payload[field_name]
            if value is not None and not isinstance(value, dict):
                logger.warning(
                    f"Compressed trace phase payload field {field_name} is not an object for part_id={part.id}",
                    event="trace_phase_payload.field_invalid",
                    data={"part_id": part.id, "field": field_name, "value_type": type(value).__name__},
                )
                continue
            updates[field_name] = value

        hydrated_parts.append(part.model_copy(update=updates) if updates else part)
    return hydrated_parts


async def execute_artifact_conversation_activity_bump(session: Any, conversation_id: str) -> None:
    await session.execute(
        text(
            "UPDATE conversations "
            "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
            "    replay_version = replay_version + 1 "
            "WHERE id = :conversation_id"
        ),
        {"now": utc_now_aware(), "conversation_id": conversation_id},
    )


async def reserve_conversation_part_seq_block_in_session(
    session: AsyncSession,
    *,
    conversation_id: str,
    block_size: int,
) -> int:
    """Reserve seqs after clamping the counter to persisted parts."""
    validate_conversation_part_seq_block_size(block_size)
    await response_write_fences.fence_current_root_turn(session, conversation_id)

    result = await session.execute(
        text(
            """
            UPDATE conversations
            SET next_conversation_part_seq = GREATEST(
                next_conversation_part_seq,
                (
                    SELECT COALESCE(MAX(seq), -1) + 1
                    FROM conversation_parts
                    WHERE conversation_id = :conversation_id
                )
            ) + :block_size
            WHERE id = :conversation_id
            RETURNING next_conversation_part_seq - :block_size AS start_seq
            """
        ),
        {"conversation_id": conversation_id, "block_size": block_size},
    )
    row = result.first()
    if row is None:
        raise ValueError(f"Conversation not found: {conversation_id}")
    return int(row.start_seq)


def validate_conversation_part_seq_block_size(block_size: int) -> None:
    if type(block_size) is not int:
        raise ValueError("block_size must be an integer")
    if block_size <= 0:
        raise ValueError("block_size must be > 0")


async def upsert_system_events_or_bump_conversation_activity(
    session: AsyncSession,
    *,
    conversation_id: str,
    system_events: Sequence[JsonObject],
) -> None:
    if system_events:
        await upsert_system_event_parts(
            session,
            conversation_id=conversation_id,
            system_events=system_events,
        )
    else:
        await bump_conversation_activity_for_artifact(session, conversation_id)


async def build_system_events(
    builder: Callable[..., Awaitable[Sequence[JsonObject]] | Sequence[JsonObject]] | None,
    *args: Any,
) -> Sequence[JsonObject]:
    if builder is None:
        return ()
    result = builder(*args)
    if isawaitable(result):
        return await result
    return result


def raise_if_artifact_version_mismatch(
    db_artifact: ArtifactInstance,
    artifact_id: str,
    expected_version: int | None,
) -> None:
    if expected_version is None:
        return
    stored = db_artifact.content
    stored_ver = stored.get("version") if isinstance(stored, dict) else None
    if stored_ver != expected_version:
        raise OptimisticLockError(
            f"Optimistic lock failed: artifact {artifact_id} version is "
            f"{stored_ver!r}, expected {expected_version} (concurrent update?)"
        )


async def insert_conversation_part_in_session(
    session: AsyncSession, part: ConversationPartData, *, commit: bool
) -> ConversationPartData:
    """Insert a part after its owning generated-write or typed-input guard."""
    db_part = conversation_part_model_from_data(part)
    session.add(db_part)
    await bump_conversation_activity_for_part(session, part)
    if commit:
        await session.commit()
    else:
        await session.flush()
    return conversation_part_to_data(db_part)


def conversation_parts_query(
    conversation_id: str,
    parent_call_id: str | None = "__unset__",
    limit: int | None = None,
    min_seq: int | None = None,
    part_type: str | None = None,
    part_types: Collection[str] | None = None,
    root_call_id: str | None = None,
    extra_metadata_contains: JsonObject | None = None,
    include_replaced: bool = False,
    newest_first: bool = False,
    root_scope_only: bool = False,
    max_seq: int | None = None,
) -> Select[tuple[ConversationPart]]:
    stmt = select(ConversationPart).where(
        ConversationPart.conversation_id == conversation_id,
    )
    if not include_replaced:
        stmt = stmt.where(active_parts_filter())
    if min_seq is not None:
        # Strict greater: ``min_seq = max_covered_seq``, so
        # ``>=`` would re-return the boundary part — duplicating
        # the last summarised part in the checkpoint window and
        # always falling the rebuilder through to a full rebuild.
        stmt = stmt.where(ConversationPart.seq > min_seq)
    if max_seq is not None:
        stmt = stmt.where(ConversationPart.seq <= max_seq)
    if part_type is not None:
        stmt = stmt.where(ConversationPart.part_type == part_type)
    if part_types is not None:
        stmt = stmt.where(ConversationPart.part_type.in_(part_types))
    if root_call_id is not None:
        stmt = stmt.where(ConversationPart.root_call_id == root_call_id)
    if extra_metadata_contains is not None:
        stmt = stmt.where(ConversationPart.extra_metadata.contains(extra_metadata_contains))
    if root_scope_only:
        root_call_ids = (
            select(ConversationPart.call_id)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.call_id.is_not(None),
            )
            .scalar_subquery()
        )
        stmt = stmt.where(
            or_(
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.parent_call_id == ConversationPart.root_call_id,
                ConversationPart.parent_call_id.in_(root_call_ids),
            )
        )
    if parent_call_id != "__unset__":
        if parent_call_id is None:
            stmt = stmt.where(ConversationPart.parent_call_id.is_(None))
        else:
            stmt = stmt.where(ConversationPart.parent_call_id == parent_call_id)
    if newest_first:
        stmt = stmt.order_by(
            ConversationPart.seq.desc(),
            ConversationPart.started_at.desc(),
            ConversationPart.id.desc(),
        )
    else:
        stmt = stmt.order_by(
            ConversationPart.seq,
            ConversationPart.started_at,
            ConversationPart.id,
        )
    if limit is not None:
        stmt = stmt.limit(limit)
    return stmt


def conversation_part_to_data(db_part: ConversationPart) -> ConversationPartData:
    return ConversationPartData(
        id=db_part.id,
        conversation_id=db_part.conversation_id,
        part_type=typing_cast(ConversationPartType, db_part.part_type),
        seq=db_part.seq,
        content=db_part.content,
        enrichment_data=db_part.enrichment_data,
        call_id=db_part.call_id,
        parent_call_id=db_part.parent_call_id,
        root_call_id=db_part.root_call_id,
        tool_name=db_part.tool_name,
        input_data=db_part.input_data,
        output_data=db_part.output_data,
        error_info=db_part.error_info,
        status=typing_cast(ConversationPartStatus | None, db_part.status),
        started_at=db_part.started_at,
        completed_at=db_part.completed_at,
        duration_ms=db_part.duration_ms,
        replaced_at=db_part.replaced_at,
        display_metadata=db_part.display_metadata,
        extra_metadata=db_part.extra_metadata,
        feedback=typing_cast(ConversationPartFeedback | None, db_part.feedback),
        feedback_updated_at=db_part.feedback_updated_at,
    )
