"""Shared Agent Lab conversation classification helpers."""

from __future__ import annotations

from collections.abc import Mapping

from framework.database.base import AGENT_LAB_ORIGIN_TYPE

AGENT_LAB_METADATA_KEY = "agent_lab"
AGENT_LAB_METADATA_KEYS = frozenset({AGENT_LAB_METADATA_KEY})
AGENT_LAB_RECORD_TYPE_KEY = "record_type"
AGENT_LAB_SESSION_RECORD_TYPE = "session"
AGENT_LAB_CHILD_RECORD_TYPE = "lane"


def _conversation_metadata(conversation: object) -> Mapping[str, object]:
    metadata = getattr(conversation, "metadata", None)
    if isinstance(metadata, Mapping):
        return metadata
    # SQLAlchemy declarative models expose a non-conversation ``metadata`` attribute;
    # their persisted JSON metadata is mapped as ``extra_metadata``.
    extra_metadata = getattr(conversation, "extra_metadata", None)
    return extra_metadata if isinstance(extra_metadata, Mapping) else {}


def _conversation_origin_type(conversation: object) -> str | None:
    origin_type = getattr(conversation, "origin_type", None)
    return origin_type if isinstance(origin_type, str) else None


def contains_agent_lab_metadata(metadata: Mapping[str, object] | None) -> bool:
    """Whether public conversation metadata attempts to use Agent Lab-owned top-level keys."""
    return isinstance(metadata, Mapping) and any(key in metadata for key in AGENT_LAB_METADATA_KEYS)


def agent_lab_uses_legacy_target_format(conversation: object) -> bool:
    """Whether an Agent Lab session still contains pre-candidate identifiers."""
    metadata = _conversation_metadata(conversation)
    session_metadata = metadata.get(AGENT_LAB_METADATA_KEY)
    if not isinstance(session_metadata, Mapping):
        return False
    if "targets" in session_metadata:
        return True
    raw_lanes = session_metadata.get("lanes")
    if isinstance(raw_lanes, list) and any(
        isinstance(lane, Mapping) and "target_id" in lane and "candidate_id" not in lane for lane in raw_lanes
    ):
        return True
    auto = session_metadata.get("auto")
    raw_proposals = auto.get("proposals") if isinstance(auto, Mapping) else None
    return isinstance(raw_proposals, list) and any(
        isinstance(proposal, Mapping) and "approved_target_id" in proposal and "approved_candidate_id" not in proposal
        for proposal in raw_proposals
    )


def is_agent_lab_session_conversation(conversation: object) -> bool:
    """Whether this conversation is the Agent Lab parent session record."""
    metadata = _conversation_metadata(conversation)
    session_metadata = metadata.get(AGENT_LAB_METADATA_KEY)
    if not isinstance(session_metadata, Mapping):
        return False
    candidates = session_metadata.get("candidates")
    if "candidates" not in session_metadata:
        candidates = session_metadata.get("targets")
    lanes = session_metadata.get("lanes")
    return (
        _conversation_origin_type(conversation) == AGENT_LAB_ORIGIN_TYPE
        and session_metadata.get(AGENT_LAB_RECORD_TYPE_KEY) == AGENT_LAB_SESSION_RECORD_TYPE
        and isinstance(candidates, list)
        and isinstance(lanes, list)
    )


def is_agent_lab_child_conversation(conversation: object) -> bool:
    """Whether this conversation stores one Agent Lab lane's chat history."""
    return agent_lab_child_session_id(conversation) is not None


def agent_lab_child_session_id(conversation: object) -> str | None:
    """Return the parent session ID for a valid Agent Lab lane conversation."""
    metadata = _conversation_metadata(conversation)
    lane_metadata = metadata.get(AGENT_LAB_METADATA_KEY)
    lane_session_id = lane_metadata.get("session_id") if isinstance(lane_metadata, Mapping) else None
    if (
        _conversation_origin_type(conversation) != AGENT_LAB_ORIGIN_TYPE
        or not isinstance(lane_metadata, Mapping)
        or lane_metadata.get(AGENT_LAB_RECORD_TYPE_KEY) != AGENT_LAB_CHILD_RECORD_TYPE
        or not isinstance(lane_session_id, str)
        or not lane_session_id
    ):
        return None
    return lane_session_id
