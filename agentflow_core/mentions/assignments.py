"""Which mention types an agent is assigned, stored as ``agents.extra_metadata.mention_type_keys``.

An absent (null) selection assigns every mention type in the catalog, including ones created later; a list assigns
exactly the listed keys. Unassigning from an agent without a selection stores every other catalog key, so the
removal persists.
"""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Any

from agentflow_core.mentions.models import MENTION_KEY_PATTERN

AGENT_MENTION_TYPE_KEYS_METADATA_KEY = "mention_type_keys"
_METADATA_FIELD = f"agents.metadata.{AGENT_MENTION_TYPE_KEYS_METADATA_KEY}"
_MENTION_KEY_RE = re.compile(MENTION_KEY_PATTERN)


def mention_type_keys_from_metadata(metadata: dict[str, Any] | None) -> list[str] | None:
    """The agent's stored selection: ``None`` when it has none, else the exact key list."""
    value = (metadata or {}).get(AGENT_MENTION_TYPE_KEYS_METADATA_KEY)
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"{_METADATA_FIELD} must be a list")
    seen: set[str] = set()
    for key in value:
        if not isinstance(key, str) or not _MENTION_KEY_RE.fullmatch(key):
            raise ValueError(f"{_METADATA_FIELD} entries must match {MENTION_KEY_PATTERN}")
        if key in seen:
            raise ValueError(f"{_METADATA_FIELD} contains duplicate value {key!r}")
        seen.add(key)
    return list(value)


def assigned_mention_type_keys(selection: list[str] | None, catalog_keys: Sequence[str]) -> list[str]:
    """The catalog keys an agent with ``selection`` is assigned, in catalog order."""
    if selection is None:
        return list(catalog_keys)
    known = set(catalog_keys)
    missing = [key for key in selection if key not in known]
    if missing:
        raise ValueError(f"{_METADATA_FIELD} references unknown mention types: {', '.join(missing)}")
    selected = set(selection)
    return [key for key in catalog_keys if key in selected]


def selection_with(selection: list[str] | None, key: str) -> list[str] | None:
    """``selection`` after assigning ``key``: a null selection already assigns every type."""
    if selection is None or key in selection:
        return selection
    return [*selection, key]
