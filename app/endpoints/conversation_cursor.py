"""Versioned, query-bound cursors. Authorization is repeated before decoding."""

import base64
import binascii
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json

from fastapi import HTTPException, Request

from framework.conversation_pages import ConversationPageFilters, ConversationPagePosition
from framework.conversation_visibility import ConversationReadVisibility
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.identity.principal import AuthenticatedPrincipal

_ORDER = "updated_at:desc,id:desc"


def conversation_cursor_context(
    request: Request,
    principal: AuthenticatedPrincipal,
    *,
    scope: str,
    filters: ConversationPageFilters,
    visibility: ConversationReadVisibility | None,
) -> str:
    context = {
        "tenant": principal.tenant_name,
        "caller": principal.user_id,
        "credential": (principal.credential_identity or principal.identity).user_id,
        "scopes": sorted(principal.token_scopes),
        "role": principal.role,
        "token_use": principal.token_use,
        "scope": scope,
        "target": [request.headers.get(f"x-agentflow-scope-{field}") for field in ("provider", "type", "id")],
        "partitions": visibility.scope_partition_keys if visibility is not None else current_runtime_scope_partition(),
        "filters": asdict(filters),
        "order": _ORDER,
    }
    encoded = json.dumps(context, sort_keys=True, separators=(",", ":"), default=lambda value: value.isoformat())
    return hashlib.sha256(encoded.encode()).hexdigest()


def encode_conversation_cursor(position: ConversationPagePosition, *, context: str) -> str:
    updated_at = (
        position.updated_at.replace(tzinfo=timezone.utc) if position.updated_at.tzinfo is None else position.updated_at
    )
    payload = {"v": 1, "updated_at": updated_at.isoformat(), "id": position.id, "context": context, "order": _ORDER}
    return (
        base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )


def decode_conversation_cursor(cursor: str, *, context: str) -> ConversationPagePosition:
    try:
        if not cursor or len(cursor) > 4096:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw).decode().rstrip("=") != cursor:
            raise ValueError
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {"v", "updated_at", "id", "context", "order"}:
            raise ValueError
        if (
            type(payload["v"]) is not int
            or payload["v"] != 1
            or payload["order"] != _ORDER
            or payload["context"] != context
        ):
            raise ValueError
        id = payload["id"]
        if not isinstance(id, str) or not id or len(id) > 255 or id != id.strip() or any(ord(c) < 32 for c in id):
            raise ValueError
        # JSON permits lone surrogate escapes that PostgreSQL UTF-8 text cannot encode.
        id.encode("utf-8")
        if not isinstance(payload["updated_at"], str):
            raise ValueError
        updated_at = datetime.fromisoformat(payload["updated_at"])
        if updated_at.tzinfo is None:
            raise ValueError
        # Conversation timestamps are PostgreSQL timestamp WITHOUT time zone,
        # stored as UTC. The wire cursor always carries an explicit timezone.
        return ConversationPagePosition(updated_at.astimezone(timezone.utc).replace(tzinfo=None), id)
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, binascii.Error, OverflowError, RecursionError) as exc:
        raise HTTPException(400, detail="Invalid or mismatched conversation cursor.") from exc
