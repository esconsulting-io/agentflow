"""The one opaque cursor format of every personal Wiki listing.

A cursor carries the position of the last returned entry and a binding: a digest of the owner, the storage partition,
the listing name and the listing's filters. A cursor is accepted only by the listing that issued it, for the same
owner, partition and filters, and only in its exact canonical encoding.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Literal

from agentflow_core.execution.runtime_partition import PersonalScopePartition

MAX_WIKI_CURSOR_CHARS = 4096
_CURSOR_VERSION = 1

WikiListing = Literal["tree", "search", "history", "trash"]
CursorPosition = dict[str, str | int]


def _binding(
    *,
    user_id: str,
    partition: PersonalScopePartition,
    listing: WikiListing,
    filters: tuple[str | None, ...],
) -> str:
    payload = json.dumps(
        [user_id, partition.scope_partition_key, listing, list(filters)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _encode(binding: str, position: CursorPosition) -> str:
    payload = json.dumps(
        {"binding": binding, "position": position, "v": _CURSOR_VERSION},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def encode_wiki_cursor(
    position: CursorPosition,
    *,
    user_id: str,
    partition: PersonalScopePartition,
    listing: WikiListing,
    filters: tuple[str | None, ...],
) -> str:
    """Encode the position after which ``listing`` continues for this owner, partition and filters."""
    cursor = _encode(_binding(user_id=user_id, partition=partition, listing=listing, filters=filters), position)
    if len(cursor) > MAX_WIKI_CURSOR_CHARS:
        raise RuntimeError(f"wiki cursor exceeds {MAX_WIKI_CURSOR_CHARS} characters")
    return cursor


def decode_wiki_cursor(
    cursor: str,
    *,
    user_id: str,
    partition: PersonalScopePartition,
    listing: WikiListing,
    filters: tuple[str | None, ...],
) -> CursorPosition:
    """Return the position of a cursor this listing issued for this owner, partition and filters.

    Raises ``ValueError`` for anything else. The position's fields are the caller's to validate.
    """
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_WIKI_CURSOR_CHARS:
        raise ValueError("cursor is invalid")
    try:
        padding = "=" * (-len(cursor) % 4)
        payload = json.loads(base64.b64decode(f"{cursor}{padding}", altchars=b"-_", validate=True).decode("utf-8"))
    except ValueError as exc:
        raise ValueError("cursor is invalid") from exc
    if not isinstance(payload, dict) or set(payload) != {"binding", "position", "v"}:
        raise ValueError("cursor is invalid")
    version = payload["v"]
    position = payload["position"]
    if type(version) is not int or version != _CURSOR_VERSION or not isinstance(position, dict):
        raise ValueError("cursor is invalid")
    if any(type(value) not in (str, int) for value in position.values()):
        raise ValueError("cursor is invalid")
    if _encode(payload["binding"], position) != cursor:
        raise ValueError("cursor is invalid")
    if payload["binding"] != _binding(user_id=user_id, partition=partition, listing=listing, filters=filters):
        raise ValueError("cursor does not match this wiki listing")
    return position
