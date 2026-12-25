"""Validation of the filters a conversation list read accepts; each raises ``ValueError`` on a malformed filter."""

from collections.abc import Sequence

from agentflow_core.database.base import CONVERSATION_GRANT_ACCESS_LEVELS
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.principal_ref import parse_canonical_principal_id
from agentflow_core.utils.validation import is_exact_str


def validate_conversation_list_read_filters(
    *,
    access_level: str | None,
    unread: bool | None,
    viewer_user_id: str | None,
) -> None:
    if access_level is not None and access_level not in CONVERSATION_GRANT_ACCESS_LEVELS:
        raise ValueError(f"Unsupported conversation access level: {access_level}")
    if access_level is not None and viewer_user_id is None:
        raise ValueError("access_level filter requires a viewer user id")
    if unread is not None and viewer_user_id is None:
        raise ValueError("unread filter requires a viewer user id")


def validate_conversation_owner_filter(owner_user_id: str | None) -> str | None:
    if owner_user_id is None:
        return None
    try:
        return parse_canonical_principal_id(owner_user_id).user_id
    except ValueError as exc:
        raise ValueError("owner_user_id must be a canonical principal ID") from exc


def validate_conversation_owner_ids_filter(owner_user_ids: Sequence[str] | None) -> list[str] | None:
    if owner_user_ids is None:
        return None
    if not owner_user_ids:
        raise ValueError("owner_user_ids must contain canonical principal IDs")
    try:
        return [parse_canonical_principal_id(owner_user_id).user_id for owner_user_id in owner_user_ids]
    except ValueError as exc:
        raise ValueError("owner_user_ids must contain canonical principal IDs") from exc


def validate_conversation_feedback_filter(feedback: str | None) -> str | None:
    if feedback is None:
        return None
    if feedback not in {"positive", "negative", "none"}:
        raise ValueError(f"Unsupported conversation feedback filter: {feedback}")
    return feedback


def validate_conversation_metadata_key_filter(metadata_key: str | None) -> None:
    if metadata_key is not None and not is_exact_str(metadata_key):
        raise ValueError("conversation metadata_key filter must be a non-empty canonical string")


def validate_conversation_metadata_contains_filter(metadata_contains: JsonObject | None) -> None:
    if metadata_contains is None:
        return
    if not isinstance(metadata_contains, dict) or not metadata_contains:
        raise ValueError("conversation metadata_contains filter must be a non-empty JSON object")


def validate_conversation_attention_viewer_scope(
    *,
    attention_user_id: str | None,
    viewer_user_id: str | None,
) -> None:
    if attention_user_id is not None and viewer_user_id is not None and attention_user_id != viewer_user_id:
        raise ValueError("conversation filters require attention_user_id and viewer_user_id to match")
