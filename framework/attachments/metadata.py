"""Helpers for interpreting persisted attachment metadata."""

from typing import Any


def metadata_conversation_id(metadata: dict[str, Any]) -> str | None:
    """Return a canonical conversation ID stored on attachment metadata."""
    value = metadata.get("conversation_id")
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        return None
    return value if value == value.strip() else None


def attachment_belongs_to_conversation(
    conversation_id: str, *, row_conversation_id: object, metadata_conversation_id: object
) -> bool:
    """Preserve the original chat for reset-orphaned files; an existing row link wins."""
    if row_conversation_id:
        return isinstance(row_conversation_id, str) and row_conversation_id == conversation_id
    return isinstance(metadata_conversation_id, str) and metadata_conversation_id == conversation_id


__all__ = ["attachment_belongs_to_conversation", "metadata_conversation_id"]
