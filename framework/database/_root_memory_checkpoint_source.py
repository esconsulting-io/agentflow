"""Steps of ``PostgreSQLDatabase.compare_and_set_root_memory_checkpoint_source`` that need no stored-history rebuild."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, cast as typing_cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.base import SYSTEM_EVENT_PART_TYPE, is_user_visible_part
from framework.database.migration_models import ConversationPart
from framework.services.system_events import SystemEventKind, build_system_event
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.json_types import JsonObject

# How many times a root checkpoint re-verifies its source when the conversation moved between the unlocked
# verification and the locked compare-and-write.
CHECKPOINT_SOURCE_ATTEMPTS = 3


class _PartWriter(Protocol):
    def _apply_part_updates(self, row: ConversationPart, updates: dict[str, Any]) -> bool: ...

    async def _insert_conversation_part_in_session(self, session: AsyncSession, part: Any, *, commit: bool) -> Any: ...


def checkpoint_source_inputs_unverifiable(
    *,
    checkpoint: JsonObject,
    summary_material: JsonObject,
    compacted_count: int,
    parent_call_id: str | None,
    root_call_id: str | None,
) -> bool:
    """Whether the request itself cannot be bound to a root source, before any row is read."""
    if parent_call_id is not None or compacted_count < 0 or root_call_id is None:
        return True
    if summary_material.get("messages") is None:
        return True
    if checkpoint.get("native_compaction") is not None:
        return not isinstance(summary_material.get("request_input_sha256"), str)
    return not isinstance(summary_material.get("formatted_messages"), list)


def is_message_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(message, dict) for message in value)


def match_summary_source_messages(
    source_messages: list[JsonObject],
    expanded_prefix: list[JsonObject],
    canonical: Callable[[JsonObject], str],
) -> list[JsonObject] | None:
    """Find each summarizer input message, in order, in the expanded stored prefix; ``None`` when one is missing."""
    candidates: list[dict[str, Any]] = []
    cursor = 0
    for message in source_messages:
        expected = canonical(message)
        index = next(
            (index for index in range(cursor, len(expanded_prefix)) if canonical(expanded_prefix[index]) == expected),
            None,
        )
        if index is None:
            return None
        candidates.append(expanded_prefix[index])
        cursor = index + 1
    return candidates


def compaction_events(
    *,
    conversation_id: str,
    checkpoint: JsonObject,
    covered_until_seq: int,
    prior_covered_seq: int,
    compacted_count: int,
    parent_call_id: str | None,
    root_call_id: str | None,
    trigger_reason: str | None,
) -> list[JsonObject]:
    """The hidden context event and the visible compaction notice a checkpoint write records."""
    events: list[dict[str, Any]] = []
    if covered_until_seq > prior_covered_seq:
        hidden = build_system_event(
            kind=SystemEventKind.HISTORY_COMPACTION_CONTEXT,
            trigger_display="History summarized",
            body="History summary checkpoint recorded.",
            metadata={
                "covered_until_seq": covered_until_seq,
                "compacted_count": compacted_count,
                "summary_storage": "conversation.metadata.llm_memory_checkpoint.summary_text",
            },
        )
        events.append(
            {
                "part_id": f"ctx_compaction_{conversation_id}_{covered_until_seq}",
                "content": hidden.content,
                "extra_metadata": hidden.extra_metadata,
                "parent_call_id": None,
                "root_call_id": None,
            }
        )
    if compacted_count > 0:
        visible_metadata: dict[str, Any] = {
            "compacted_count": compacted_count,
            "covered_until_seq": covered_until_seq,
        }
        summary_text = checkpoint.get("summary_text")
        if isinstance(summary_text, str) and summary_text.strip():
            visible_metadata["summary_text"] = summary_text.strip()
        if trigger_reason:
            visible_metadata["trigger_reason"] = trigger_reason
        visible = build_system_event(
            kind=SystemEventKind.HISTORY_COMPACTION_VISIBLE,
            trigger_display=f"Compacted {compacted_count} earlier messages into a summary",
            body=(f"A history summary checkpoint was created here covering the preceding {compacted_count} messages."),
            metadata=visible_metadata,
        )
        scope = parent_call_id or "root"
        events.append(
            {
                "part_id": f"ctx_compaction_visible_{conversation_id}_{scope}_{covered_until_seq}",
                "content": visible.content,
                "extra_metadata": visible.extra_metadata,
                "parent_call_id": parent_call_id,
                "root_call_id": root_call_id,
            }
        )
    return events


async def write_compaction_events(
    db: _PartWriter,
    session: AsyncSession,
    *,
    conversation_id: str,
    events: list[JsonObject],
    system_event_part_data: Callable[..., Any],
) -> None:
    """Refresh compaction events that already exist and insert the rest in one reserved seq block."""
    existing_parts: dict[str, Any] = {}
    new_events: list[dict[str, Any]] = []
    for event in events:
        existing = await session.get(ConversationPart, event["part_id"])
        if existing is None:
            new_events.append(event)
        else:
            if (
                typing_cast(str, existing.conversation_id) != conversation_id
                or typing_cast(str, existing.part_type) != SYSTEM_EVENT_PART_TYPE
            ):
                raise ValueError("Deterministic compaction event ID belongs to another part")
            existing_parts[event["part_id"]] = event

    start_seq = None
    if new_events:
        start_seq = await _reserve_part_seq_block(session, conversation_id, len(new_events))

    for event in existing_parts.values():
        await _refresh_compaction_event(db, session, conversation_id, event)

    for offset, event in enumerate(new_events):
        part = system_event_part_data(
            conversation_id=conversation_id,
            content=event["content"],
            part_id=event["part_id"],
            extra_metadata=event["extra_metadata"],
            parent_call_id=event["parent_call_id"],
            root_call_id=event["root_call_id"],
            seq=typing_cast(int, start_seq) + offset,
        )
        await db._insert_conversation_part_in_session(session, part, commit=False)


async def _reserve_part_seq_block(session: AsyncSession, conversation_id: str, block_size: int) -> int:
    reserved = await session.execute(
        text("""
        UPDATE conversations
        SET next_conversation_part_seq = GREATEST(
            next_conversation_part_seq,
            (SELECT COALESCE(MAX(seq), -1) + 1 FROM conversation_parts
             WHERE conversation_id = :conversation_id)
        ) + :block_size
        WHERE id = :conversation_id
        RETURNING next_conversation_part_seq - :block_size AS start_seq
        """),
        {"conversation_id": conversation_id, "block_size": block_size},
    )
    return int(reserved.scalar_one())


async def _refresh_compaction_event(
    db: _PartWriter, session: AsyncSession, conversation_id: str, event: dict[str, Any]
) -> None:
    existing = await session.get(ConversationPart, event["part_id"], with_for_update=True)
    if existing is None:
        raise RuntimeError("Existing compaction event disappeared during checkpoint write")
    db._apply_part_updates(
        existing,
        {
            "content": event["content"],
            "extra_metadata": event["extra_metadata"],
            "completed_at": utc_now_aware(),
            "replaced_at": None,
            "parent_call_id": event["parent_call_id"],
            "root_call_id": event["root_call_id"],
        },
    )
    # Match the canonical system-event upsert's visible activity bookkeeping.
    await session.execute(
        text("""
        UPDATE conversations
        SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now),
            last_message_at = CASE WHEN :is_visible
                THEN GREATEST(COALESCE(last_message_at, 'epoch'::timestamptz), :now)
                ELSE last_message_at END,
            replay_version = replay_version + 1,
            structural_version = structural_version + 1
        WHERE id = :conversation_id
        """),
        {
            "now": utc_now_aware(),
            "is_visible": is_user_visible_part(
                part_type=typing_cast(str, existing.part_type),
                parent_call_id=typing_cast(str | None, existing.parent_call_id),
                extra_metadata=typing_cast(dict[str, Any] | None, existing.extra_metadata),
            ),
            "conversation_id": conversation_id,
        },
    )
