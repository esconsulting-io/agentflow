"""Conversation metadata keys reserved for the goal summary."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentflow_core.goals.knowledge_base_context import GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY

GOAL_METADATA_ACTIVE_ID_KEY = "active_goal_id"
GOAL_METADATA_ACTIVE_STATUS_KEY = "active_goal_status"
GOAL_METADATA_ACTIVE_VERSION_KEY = "active_goal_snapshot_version"
GOAL_METADATA_ACTIVE_EVENT_SEQUENCE_KEY = "active_goal_event_sequence"
GOAL_METADATA_LAST_ID_KEY = "last_goal_id"
GOAL_METADATA_LAST_STATUS_KEY = "last_goal_status"
GOAL_METADATA_LAST_VERSION_KEY = "last_goal_snapshot_version"
GOAL_METADATA_LAST_EVENT_SEQUENCE_KEY = "last_goal_event_sequence"
GOAL_JOURNAL_METADATA_KEY = "goal_journal"

GOAL_METADATA_RESERVED_KEYS = frozenset(
    {
        GOAL_METADATA_ACTIVE_ID_KEY,
        GOAL_METADATA_ACTIVE_STATUS_KEY,
        GOAL_METADATA_ACTIVE_VERSION_KEY,
        GOAL_METADATA_ACTIVE_EVENT_SEQUENCE_KEY,
        GOAL_METADATA_LAST_ID_KEY,
        GOAL_METADATA_LAST_STATUS_KEY,
        GOAL_METADATA_LAST_VERSION_KEY,
        GOAL_METADATA_LAST_EVENT_SEQUENCE_KEY,
        GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY,
    }
)


def validate_goal_metadata_update(metadata: Mapping[str, Any] | None, field_name: str = "metadata") -> None:
    """Reject generic conversation metadata writes that forge the goal summary."""
    if metadata is None:
        return
    reserved = sorted(key for key in metadata if key in GOAL_METADATA_RESERVED_KEYS)
    if reserved:
        raise ValueError(f"{field_name} cannot include reserved goal metadata keys: {reserved}")
