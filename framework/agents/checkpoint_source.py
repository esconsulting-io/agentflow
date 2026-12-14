"""Verify a root memory checkpoint's source against stored history, without row locks (QRY-3).

``compare_and_set_root_memory_checkpoint_source`` runs this before it takes any lock, then
compares only the cursor it returns under ``FOR UPDATE``. It lives outside ``framework.database`` because it rebuilds
history through the agents layer, which imports the database package.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    MemoryCheckpoint,
    SummaryRequest,
    compaction_request_digest,
    conversation_summary_message,
)
from framework.agents.history_rebuilder import rebuild_in_session
from framework.agents.hydration_retention import replay_tool_result_evictions
from framework.artifacts.json_contract import json_values_equal
from framework.citations.egress import expand_owned_citation_messages
from framework.database._root_memory_checkpoint_source import (
    CHECKPOINT_SOURCE_ATTEMPTS,
    checkpoint_source_inputs_unverifiable,
    is_message_list,
    match_summary_source_messages,
    update_root_checkpoint,
    write_compaction_events,
)
from framework.database.connection import get_database
from framework.database.conversation_stream_notifications import notify_conversation_stream_changed
from framework.execution.root_turn_authority import RootTurnAuthorityLost
from framework.llm.memory_config import MemoryConfig
from framework.llm.message_seq import strip_seq_keys
from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY, ChildNoticeResult
from framework.services.conversation_service import ConversationService
from framework.services.response_write_fences import guard_root_memory_checkpoint_source_in_session
from framework.services.system_events import SystemEventKind, build_system_event
from framework.utils.db_session import session_scope
from framework.utils.json_types import JsonObject

_CURSOR = text("SELECT extra_metadata, structural_version, append_seq FROM conversations WHERE id = :conversation_id")
_CURSOR_FOR_UPDATE = text(
    "SELECT extra_metadata, structural_version, append_seq FROM conversations WHERE id = :conversation_id FOR UPDATE"
)


@dataclass(frozen=True)
class CheckpointSourceCursor:
    """What the source verification read: the conversation metadata and its history cursors."""

    metadata: dict[str, Any]
    structural_version: int
    append_seq: int

    @property
    def versions(self) -> tuple[int, int]:
        return self.structural_version, self.append_seq

    @property
    def previous(self) -> Any:
        return self.metadata.get("llm_memory_checkpoint")

    @property
    def stored_checkpoint(self) -> Any:
        """The stored checkpoint as the caller read it: through MemoryCheckpoint, which fills fields an older writer
        never stored."""
        previous = self.previous
        return MemoryCheckpoint.model_validate(previous).model_dump() if isinstance(previous, dict) else previous


async def read_checkpoint_source_cursor(
    session: AsyncSession, conversation_id: str, *, lock: bool
) -> CheckpointSourceCursor | None:
    """The conversation's metadata and history cursors; ``lock`` takes the row lock for the compare-and-write."""
    row = (await session.execute(_CURSOR_FOR_UPDATE if lock else _CURSOR, {"conversation_id": conversation_id})).first()
    if row is None or not isinstance(row.extra_metadata, dict):
        return None
    return CheckpointSourceCursor(
        metadata=row.extra_metadata, structural_version=row.structural_version, append_seq=row.append_seq
    )


async def verify_root_checkpoint_source(
    session: AsyncSession,
    *,
    source_json: Callable[[list[dict[str, Any]]], str],
    conversation_id: str,
    checkpoint: dict[str, Any],
    expected_checkpoint: dict[str, Any] | None,
    covered_prefix: list[dict[str, Any]],
    summary_material: dict[str, Any],
) -> CheckpointSourceCursor | str:
    """Verify the checkpoint source without row locks; the cursor it read, or the failure outcome."""
    cursor = await read_checkpoint_source_cursor(session, conversation_id, lock=False)
    if cursor is None:
        return "source_unverifiable"
    if not json_values_equal(cursor.stored_checkpoint, expected_checkpoint):
        return "checkpoint_compare_lost"
    previous = cursor.previous
    covered_until_seq = checkpoint["covered_until_seq"]

    memory_manager = ConversationMemoryManager()
    checkpoint_window = bool(
        covered_prefix
        and covered_prefix[0].get("_seq") is None
        and memory_manager._is_conversation_summary_message(covered_prefix[0])
    )
    min_seq = None
    if checkpoint_window:
        if not isinstance(previous, dict):
            return "source_unverifiable"
        min_seq = previous["covered_until_seq"]
    current_history = await rebuild_in_session(conversation_id, session, min_seq=min_seq)
    if checkpoint_window and isinstance(previous, dict):
        current_history.insert(0, conversation_summary_message(MemoryCheckpoint.model_validate(previous)))
    replay_tool_result_evictions(
        current_history,
        ConversationService.tool_result_eviction_watermark(cursor.metadata, None),
    )
    _, current_body = memory_manager._split_body_messages(current_history)
    actual_prefix = current_body[: len(covered_prefix)]
    if (
        not actual_prefix
        or actual_prefix[-1].get("_seq") != covered_until_seq
        or source_json(strip_seq_keys(actual_prefix)) != source_json(strip_seq_keys(covered_prefix))
    ):
        return "source_unverifiable"

    source_messages = summary_material["messages"]
    if not is_message_list(source_messages):
        return "source_unverifiable"
    expanded_prefix = await expand_owned_citation_messages(actual_prefix, surface="history_compaction", session=session)
    # Private seq/provenance keys are not part of the summarizer's input.
    candidates = match_summary_source_messages(
        source_messages,
        expanded_prefix,
        lambda message: source_json(strip_seq_keys([message])),
    )
    if candidates is None:
        return "source_unverifiable"
    if checkpoint.get("native_compaction") is not None:
        # The provider compacted exactly the history the request carried: re-derive it from the
        # rebuilt history and compare digests.
        if compaction_request_digest(candidates) != summary_material["request_input_sha256"]:
            return "source_unverifiable"
    else:
        memory_manager = ConversationMemoryManager(MemoryConfig.model_validate(summary_material["summary_config"]))
        groups = await memory_manager._summary_groups_for_model(
            candidates,
            request=SummaryRequest(
                model=checkpoint["fingerprint"]["summary_model"],
                prefix_tokens=summary_material["prefix_tokens"],
            ),
            prior_summary=summary_material.get("prior_summary"),
        )
        formatted = [line for group in groups for line in memory_manager._format_messages(group)]
        if formatted != summary_material["formatted_messages"]:
            return "source_unverifiable"
    return cursor


def checkpoint_source_json(messages: list[dict[str, Any]]) -> str:
    canonical = []
    for message in messages:
        result = message.get(CHILD_NOTICE_RESULT_KEY)
        if result is not None:
            if not isinstance(result, ChildNoticeResult):
                raise ValueError("Invalid child-notice result in checkpoint source")
            # Its declared serialization excludes the per-model fitted preview, preserving original provenance.
            message = {**message, CHILD_NOTICE_RESULT_KEY: result.model_dump(mode="json")}
        canonical.append(message)
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False)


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


async def compare_and_set_root_memory_checkpoint_source(
    *,
    conversation_id: str,
    checkpoint: JsonObject,
    expected_checkpoint: JsonObject | None,
    issuer: JsonObject,
    scope_partition_key: str | None,
    covered_prefix: list[JsonObject],
    summary_material: JsonObject,
    compacted_count: int,
    parent_call_id: str | None,
    root_call_id: str | None,
    trigger_reason: str | None,
) -> str:
    """Atomically commit a source-verified root checkpoint and its events.

    Optimistic: the source is verified (history rebuild, citation expansion, summary regrouping) without any row
    lock, against a snapshot of the conversation's ``structural_version`` and ``append_seq``. The write
    transaction then locks lease, run and conversation, and commits only when the stored checkpoint and both
    cursors still match that snapshot. A concurrent append re-runs the verification, at most
    ``CHECKPOINT_SOURCE_ATTEMPTS`` times.
    """
    db = await get_database()
    if checkpoint_source_inputs_unverifiable(
        checkpoint=checkpoint,
        summary_material=summary_material,
        compacted_count=compacted_count,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
    ):
        return "source_unverifiable"
    covered_until_seq = checkpoint.get("covered_until_seq")
    if type(covered_until_seq) is not int:
        return "source_unverifiable"

    try:
        for _attempt in range(CHECKPOINT_SOURCE_ATTEMPTS):
            async with session_scope(db, None) as session:
                verified = await verify_root_checkpoint_source(
                    session,
                    source_json=checkpoint_source_json,
                    conversation_id=conversation_id,
                    checkpoint=checkpoint,
                    expected_checkpoint=expected_checkpoint,
                    covered_prefix=covered_prefix,
                    summary_material=summary_material,
                )
            if isinstance(verified, str):
                return verified

            async with session_scope(db, None) as session:
                await session.begin()
                parsed_issuer = await guard_root_memory_checkpoint_source_in_session(
                    session, issuer, scope_partition_key=scope_partition_key
                )
                if (
                    parsed_issuer.conversation_id != conversation_id
                    or parsed_issuer.response_root_call_id != root_call_id
                ):
                    return "source_unverifiable"
                locked = await read_checkpoint_source_cursor(session, conversation_id, lock=True)
                if locked is None:
                    return "source_unverifiable"
                if not json_values_equal(locked.stored_checkpoint, expected_checkpoint):
                    return "checkpoint_compare_lost"
                if locked.versions != verified.versions or ConversationService.tool_result_eviction_watermark(
                    locked.metadata, None
                ) != ConversationService.tool_result_eviction_watermark(verified.metadata, None):
                    # History moved after verification; release the locks and verify again.
                    await session.rollback()
                    continue

                previous = verified.previous
                events = compaction_events(
                    conversation_id=conversation_id,
                    checkpoint=checkpoint,
                    covered_until_seq=covered_until_seq,
                    prior_covered_seq=(previous.get("covered_until_seq", -1) if isinstance(previous, dict) else -1),
                    compacted_count=compacted_count,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    trigger_reason=trigger_reason,
                )

                if not await update_root_checkpoint(session, conversation_id, checkpoint):
                    return "checkpoint_compare_lost"

                await write_compaction_events(
                    db,
                    session,
                    conversation_id=conversation_id,
                    events=events,
                    system_event_part_data=ConversationService._system_event_part_data,
                )

                await session.commit()
            await notify_conversation_stream_changed(conversation_id)
            return "checkpoint_written"
        return "checkpoint_compare_lost"
    except SQLAlchemyError as e:
        e.add_note(f"Failed source-bound memory checkpoint conversation_id={conversation_id}")
        raise
    except RootTurnAuthorityLost:
        return "source_unverifiable"
