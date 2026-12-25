"""Strict positions for the live personal-memory management order."""

import base64
import binascii
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Literal
from uuid import UUID


@dataclass(frozen=True)
class MemoryListPosition:
    kind: Literal["core", "archival"]
    scope: Literal["user", "agent"]
    updated_at: datetime
    id: str


def memory_list_binding(
    *, tenant: str, owner: str, partition: str | None, scope: str, agent_id: str | None, kind: str | None
) -> str:
    payload = [tenant, owner, partition, scope, agent_id, kind, "kind:core,scope:user,updated_at:desc,id:desc"]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _utc_z(instant: datetime) -> str:
    """The cursor's UTC wall clock ending in ``Z`` (a naive instant is UTC)."""
    aware = instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant.astimezone(timezone.utc)
    return aware.isoformat().removesuffix("+00:00") + "Z"


def encode_memory_cursor(position: MemoryListPosition, *, binding: str) -> str:
    payload = {**asdict(position), "updated_at": _utc_z(position.updated_at), "v": 1, "binding": binding}
    return (
        base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )


def decode_memory_cursor(cursor: str, *, binding: str) -> MemoryListPosition:
    try:
        if not cursor or len(cursor) > 2048:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {"kind", "scope", "updated_at", "id", "v", "binding"}:
            raise ValueError
        if type(payload["v"]) is not int or payload["v"] != 1 or payload["binding"] != binding:
            raise ValueError
        if payload["kind"] not in ("core", "archival") or payload["scope"] not in ("user", "agent"):
            raise ValueError
        if not isinstance(payload["id"], str) or str(UUID(payload["id"])) != payload["id"]:
            raise ValueError
        stamp = payload["updated_at"]
        if not isinstance(stamp, str) or not stamp.endswith("Z"):
            raise ValueError
        instant = datetime.fromisoformat(stamp[:-1])
        if instant.tzinfo is not None:
            raise ValueError
        instant = instant.replace(tzinfo=timezone.utc)
        position = MemoryListPosition(payload["kind"], payload["scope"], instant, payload["id"])
        if encode_memory_cursor(position, binding=binding) != cursor:
            raise ValueError
        return position
    except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error, RecursionError, OverflowError) as exc:
        raise ValueError("Invalid or mismatched memory cursor.") from exc
