"""Conversation search and bounded windows for current and past recall."""

from collections.abc import Collection
from datetime import datetime

from agentflow_core.database.base import ConversationPartData, ConversationRecallMatch
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_read_store import ConversationReadStore
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition


async def search_conversations_for_recall(
    query: str,
    *,
    user_id: str,
    agent_id: str | None,
    limit: int = 5,
    min_score: float = 0.0,
    exclude_origin_type: str | None = None,
    exclude_conversation_id: str | None = None,
    conversation_id: str | None = None,
    parent_call_id: str | None = None,
    started_after: datetime | None = None,
    started_before: datetime | None = None,
) -> list[ConversationRecallMatch]:
    """FTS-rank conversations for the recall tool layer.

    Past recall returns one best anchor per conversation. Exact
    current-chat recall may return several part anchors from its one
    conversation so separated matching turns are not discarded.
    """
    if (agent_id is None) == (conversation_id is None):
        raise ValueError("search_conversations_for_recall requires exactly one of agent_id or conversation_id")
    if conversation_id is not None and exclude_conversation_id is not None:
        raise ValueError("exclude_conversation_id cannot be combined with exact conversation_id scope")
    if parent_call_id is not None and conversation_id is None:
        raise ValueError("parent_call_id requires exact conversation_id scope")
    return await ConversationReadStore(await get_database()).search_conversations_for_recall(
        query,
        user_id=user_id,
        agent_id=agent_id,
        limit=limit,
        min_score=min_score,
        exclude_origin_type=exclude_origin_type,
        exclude_conversation_id=exclude_conversation_id,
        conversation_id=conversation_id,
        parent_call_id=parent_call_id,
        started_after=started_after,
        started_before=started_before,
        scope_partition_key=current_runtime_scope_partition(),
    )


async def get_conversation_parts_around_seqs(
    conversation_id: str,
    anchor_seqs: Collection[int],
    *,
    radius: int,
    parent_call_id: str | None = None,
) -> list[ConversationPartData]:
    """Load bounded all-scope or exact-execution windows around current-recall anchors in one query."""
    return await ConversationPartReadStore(await get_database()).get_conversation_parts_around_seqs(
        conversation_id,
        anchor_seqs,
        radius=radius,
        parent_call_id=parent_call_id,
    )
