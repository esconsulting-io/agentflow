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


__all__ = ["metadata_conversation_id"]
