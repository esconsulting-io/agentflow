"""Exact opaque keyset positions, bound to an authorized listing by its owner."""

import base64
import binascii
from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
from typing import Literal


def _encode_position(position: dict[str, str], *, context: str, order: str) -> str:
    payload = {"v": 1, **position, "context": context, "order": order}
    return (
        base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )


def _decode_position(cursor: str, *, context: str, order: str, fields: tuple[str, ...]) -> dict[str, str]:
    try:
        if not cursor or len(cursor) > 4096:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw).decode().rstrip("=") != cursor:
            raise ValueError
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {"v", "context", "order", *fields}:
            raise ValueError
        if (
            type(payload["v"]) is not int
            or payload["v"] != 1
            or payload["order"] != order
            or payload["context"] != context
        ):
            raise ValueError
        if any(type(payload[field]) is not str for field in fields):
            raise ValueError
        return {field: payload[field] for field in fields}
    except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error, OverflowError, RecursionError) as exc:
        raise ValueError("Invalid or mismatched listing cursor.") from exc


def listing_context(**parts: object) -> str:
    """Digest of everything a page depends on (caller, filters), so a cursor cannot cross into another listing.

    The digest, not the parts, travels in the cursor: the opaque token never carries a caller's identity or filters.
    """
    encoded = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def encode_keyset_cursor(position: Mapping[str, str], *, context: str, order: str) -> str:
    """An opaque cursor for the last row of a page, ordered by ``order`` (for example ``"created_at:desc,id:desc"``)."""
    return _encode_position(dict(position), context=context, order=order)


def decode_keyset_cursor(cursor: str, *, context: str, order: str, fields: tuple[str, ...]) -> dict[str, str]:
    """The exact position ``encode_keyset_cursor`` wrote, or ``ValueError`` for any other token, listing or order."""
    position = _decode_position(cursor, context=context, order=order, fields=fields)
    for value in position.values():
        _require_identifier(value)
    return position


def _require_identifier(value: str) -> None:
    if not value or len(value) > 255 or value != value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid listing position.")
    value.encode("utf-8")


def encode_timestamp_cursor(timestamp: datetime, id: str, *, context: str, field: str) -> str:
    instant = timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp
    return _encode_position({field: instant.isoformat(), "id": id}, context=context, order=f"{field}:desc,id:desc")


def decode_timestamp_cursor(cursor: str, *, context: str, field: str) -> tuple[datetime, str]:
    try:
        position = _decode_position(cursor, context=context, order=f"{field}:desc,id:desc", fields=(field, "id"))
        _require_identifier(position["id"])
        instant = datetime.fromisoformat(position[field])
        if instant.tzinfo is None:
            raise ValueError
        return instant.astimezone(timezone.utc).replace(tzinfo=None), position["id"]
    except (ValueError, UnicodeError, OverflowError) as exc:
        raise ValueError("Invalid or mismatched listing cursor.") from exc


def decode_timestamptz_cursor(
    cursor: str, *, context: str, field: Literal["created_at", "updated_at"]
) -> tuple[datetime, str]:
    """Like ``decode_timestamp_cursor`` but keep the UTC offset, for listings over timestamptz columns (CQ-038)."""
    instant, row_id = decode_timestamp_cursor(cursor, context=context, field=field)
    return instant.replace(tzinfo=timezone.utc), row_id


def encode_named_cursor(name: str, id: str, *, context: str) -> str:
    return _encode_position({"name": name, "id": id}, context=context, order="name:asc,id:asc")


def decode_named_cursor(cursor: str, *, context: str) -> tuple[str, str]:
    try:
        position = _decode_position(cursor, context=context, order="name:asc,id:asc", fields=("name", "id"))
        _require_identifier(position["name"])
        _require_identifier(position["id"])
        return position["name"], position["id"]
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Invalid or mismatched listing cursor.") from exc
