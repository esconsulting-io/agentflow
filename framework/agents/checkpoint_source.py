"""Verify a root memory checkpoint's source against stored history, without row locks (QRY-3).

``PostgreSQLDatabase.compare_and_set_root_memory_checkpoint_source`` runs this before it takes any lock, then
compares only the cursor it returns under ``FOR UPDATE``. It lives outside ``framework.database`` because it rebuilds
history through the agents layer, which imports the database package.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    MemoryCheckpoint,
    MemoryConfig,
    SummaryRequest,
    compaction_request_digest,
    conversation_summary_message,
)
from framework.agents.history_rebuilder import rebuild_in_session
from framework.agents.hydration_retention import replay_tool_result_evictions
from framework.agents.message_seq import strip_seq_keys
from framework.artifacts.json_contract import json_values_equal
from framework.citations.egress import expand_owned_citation_messages
from framework.database._root_memory_checkpoint_source import is_message_list, match_summary_source_messages
from framework.services.conversation_service import ConversationService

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
