"""Pure predicates behind ``ConversationReadStore._conversation_list_filters`` that need no database state."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, exists

from agentflow_core.database.base import AGENT_TEXT_PART_TYPE
from agentflow_core.database.migration_models import (
    Conversation,
    ConversationContextRef,
    ConversationPart,
    visible_root_message_part_filter,
)


def feedback_filter(feedback: str) -> Any:
    """Conversations whose visible root replies carry the ``positive``, ``negative`` or ``none`` feedback."""
    positive_feedback = exists().where(
        ConversationPart.conversation_id == Conversation.id,
        ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
        *visible_root_message_part_filter(),
        ConversationPart.feedback == "thumbs_up",
    )
    negative_feedback = exists().where(
        ConversationPart.conversation_id == Conversation.id,
        ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
        *visible_root_message_part_filter(),
        ConversationPart.feedback == "thumbs_down",
    )
    if feedback == "positive":
        return positive_feedback
    if feedback == "negative":
        return negative_feedback
    if feedback == "none":
        return and_(~positive_feedback, ~negative_feedback)
    raise ValueError(f"Unsupported conversation feedback filter: {feedback}")


def context_ref_filter_clause(context_ref_filter: dict[str, str]) -> Any:
    """Conversations linked to the external record ``context_ref_filter`` names, optionally by relationship."""
    ref_conditions = [
        ConversationContextRef.conversation_id == Conversation.id,
        ConversationContextRef.ref_system == context_ref_filter["ref_system"],
        ConversationContextRef.ref_type == context_ref_filter["ref_type"],
        ConversationContextRef.ref_id == context_ref_filter["ref_id"],
    ]
    if context_ref_filter.get("relationship"):
        ref_conditions.append(ConversationContextRef.relationship == context_ref_filter["relationship"])
    return exists().where(*ref_conditions)


def origin_type_filters(origin_types: Sequence[str], *, exclude: bool) -> list[Any]:
    """Zero or one predicate keeping (or, with ``exclude``, dropping) the validated origin types."""
    if len(origin_types) == 1:
        return [Conversation.origin_type != origin_types[0] if exclude else Conversation.origin_type == origin_types[0]]
    if origin_types:
        return [~Conversation.origin_type.in_(origin_types) if exclude else Conversation.origin_type.in_(origin_types)]
    return []
