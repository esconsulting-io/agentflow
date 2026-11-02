"""Conversation marker projection helpers for conversational goals."""

from __future__ import annotations

from typing import cast
import uuid

from framework.database.base import (
    ConversationMarkerData,
    ConversationMarkerKind,
)
from framework.goals.models import GoalCheckpoint, GoalRunData

GOAL_MARKER_SOURCE_TYPE = "goal"
ATTENTION_REMINDERS_METADATA_KEY = "attention_reminders"
ATTENTION_REMINDER_ACTOR_ID = "attention_reminder"


def goal_attention_marker_id(goal_id: str) -> str:
    return f"cm_goal_{uuid.uuid5(uuid.NAMESPACE_URL, f'goal:{goal_id}').hex[:24]}"


def goal_user_attention_marker_kind(checkpoint: GoalCheckpoint) -> ConversationMarkerKind | None:
    """Return the conversation marker kind requested by this checkpoint."""
    if checkpoint.outcome != "ask_user":
        return None
    if checkpoint.attention_marker_kind is None:
        return "needs_reply"
    return cast(ConversationMarkerKind, checkpoint.attention_marker_kind)


def goal_attention_marker_kind(
    goal: GoalRunData,
    *,
    marker_kind: ConversationMarkerKind | None = None,
) -> ConversationMarkerKind | None:
    """Return the marker kind implied by a goal's current user-facing state."""
    if goal.archived_at is not None:
        return None
    if marker_kind is not None:
        if goal.status != "waiting":
            raise ValueError("goal attention marker kind can only be projected while the goal is waiting")
        return marker_kind
    if goal.status == "blocked":
        return "needs_review"
    return None


def goal_attention_marker_value(goal: GoalRunData) -> dict[str, str | int]:
    value: dict[str, str | int] = {
        "goal_id": goal.id,
        "status": goal.status,
        "version": goal.version,
    }
    if goal.current_status_message is not None:
        value["status_message"] = goal.current_status_message
    return value


def visible_goal_attention_marker(
    marker: ConversationMarkerData | None,
    *,
    conversation_id: str,
    goal_id: str,
    user_id: str | None = None,
) -> ConversationMarkerData | None:
    """Return a goal marker only when it belongs to this conversation and viewer."""
    if marker is None:
        return None
    if marker.conversation_id != conversation_id:
        return None
    if marker.source_type != GOAL_MARKER_SOURCE_TYPE or marker.source_id != goal_id:
        return None
    if marker.state != "active":
        return None
    if marker.user_id is not None and (user_id is None or marker.user_id != user_id):
        return None
    return marker
