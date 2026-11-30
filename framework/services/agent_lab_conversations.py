"""Shared Agent Lab conversation classification helpers."""

from __future__ import annotations

from collections.abc import Mapping

from framework.database.base import AGENT_LAB_ORIGIN_TYPE

AGENT_LAB_METADATA_KEY = "agent_lab"
AGENT_LAB_METADATA_KEYS = frozenset({AGENT_LAB_METADATA_KEY})
AGENT_LAB_CANDIDATES_KEY = "candidates"
AGENT_LAB_CONVERSATION_ID_KEY = "conversation_id"
AGENT_LAB_EXPERIMENT_ID_KEY = "experiment_id"
AGENT_LAB_CANDIDATE_ID_KEY = "candidate_id"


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


def is_agent_lab_session_conversation(conversation: object) -> bool:
    """Whether this conversation is the Agent Lab parent session record."""
    metadata = _conversation_metadata(conversation)
    session_metadata = metadata.get(AGENT_LAB_METADATA_KEY)
    if not isinstance(session_metadata, Mapping):
        return False
    candidates = session_metadata.get(AGENT_LAB_CANDIDATES_KEY)
    return _conversation_origin_type(conversation) == AGENT_LAB_ORIGIN_TYPE and isinstance(candidates, list)


def is_agent_lab_candidate_conversation(conversation: object) -> bool:
    """Whether this conversation stores one Agent Lab candidate's chat history."""
    return agent_lab_candidate_experiment_id(conversation) is not None


def agent_lab_candidate_experiment_id(conversation: object) -> str | None:
    """Return the parent experiment ID for a valid Agent Lab candidate conversation."""
    metadata = _conversation_metadata(conversation)
    candidate_metadata = metadata.get(AGENT_LAB_METADATA_KEY)
    experiment_id = (
        candidate_metadata.get(AGENT_LAB_EXPERIMENT_ID_KEY) if isinstance(candidate_metadata, Mapping) else None
    )
    candidate_id = (
        candidate_metadata.get(AGENT_LAB_CANDIDATE_ID_KEY) if isinstance(candidate_metadata, Mapping) else None
    )
    if (
        _conversation_origin_type(conversation) != AGENT_LAB_ORIGIN_TYPE
        or not isinstance(candidate_metadata, Mapping)
        or not isinstance(experiment_id, str)
        or not experiment_id
        or not isinstance(candidate_id, str)
        or not candidate_id
    ):
        return None
    return experiment_id


def agent_lab_lane_job_id(conversation_id: str, message_id: str) -> str:
    """One durable dispatch identity for an exact candidate conversation and response."""
    import hashlib
    import json

    identity = json.dumps([conversation_id, message_id], separators=(",", ":"))
    return f"agent_lab_lane_{hashlib.sha256(identity.encode()).hexdigest()}"
