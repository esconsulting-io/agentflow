"""Select and rebuild persisted history for foreground and automated root turns."""

from typing import Any

from pydantic import ValidationError

from agentflow_core.agents.memory_checkpoint import (
    MemoryCheckpoint,
    conversation_summary_message,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.base import ConversationData
from agentflow_core.database.child_notice_receipts import unconsumed_receipt_seqs
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def root_history_checkpoint(conversation: ConversationData) -> MemoryCheckpoint | None:
    metadata = conversation.metadata
    raw = metadata.get(ConversationService.MEMORY_CHECKPOINT_METADATA_KEY)
    if not isinstance(raw, dict):
        return None
    try:
        checkpoint = MemoryCheckpoint.model_validate(raw)
    except ValidationError as exc:
        logger.debug(f"Skipping invalid memory checkpoint: {exc.error_count()} validation errors")
        return None
    if not checkpoint.summary_text or checkpoint.covered_until_seq <= 0:
        return None
    if any(seq <= checkpoint.covered_until_seq for seq in unconsumed_receipt_seqs(metadata)):
        return None
    return checkpoint


async def rebuild_root_history(
    conversation_id: str, *, conversation: ConversationData | None, checkpoint: MemoryCheckpoint | None
) -> list[dict[str, Any]]:
    history = await history_rebuilder.rebuild(
        conversation_id,
        parent_call_id=None,
        min_seq=checkpoint.covered_until_seq if checkpoint else None,
        conversation=conversation if checkpoint is None else None,
    )
    if checkpoint:
        history.insert(0, conversation_summary_message(checkpoint))
    return history
