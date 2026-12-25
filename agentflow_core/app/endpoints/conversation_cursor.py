"""Versioned, query-bound cursors. Authorization is repeated before decoding."""

from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
from typing import Protocol, TypeVar

from fastapi import Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.conversation_visibility import ConversationReadVisibility
from agentflow_core.database.conversation_pages import ConversationPageFilters, ConversationPagePosition
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import (
    decode_keyset_cursor,
    decode_timestamp_cursor,
    encode_keyset_cursor,
    encode_timestamp_cursor,
)
from agentflow_core.utils.datetime_utils import as_utc_aware

_ORDER = "updated_at:desc,id:desc"
_SEQ_ORDER = "seq:asc"


class _UpdatedAtRow(Protocol):
    @property
    def updated_at(self) -> datetime: ...
    @property
    def id(self) -> str: ...


_Row = TypeVar("_Row", bound=_UpdatedAtRow)


def conversation_cursor_context(
    request: Request,
    principal: AuthenticatedPrincipal,
    *,
    scope: str,
    filters: ConversationPageFilters,
    visibility: ConversationReadVisibility | None,
) -> str:
    filter_values = asdict(filters)
    if filter_values["title_query"] is None:
        del filter_values["title_query"]
    if filter_values["metadata_contains"] is None:
        del filter_values["metadata_contains"]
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
        "filters": filter_values,
        "order": _ORDER,
    }
    encoded = json.dumps(context, sort_keys=True, separators=(",", ":"), default=lambda value: value.isoformat())
    return hashlib.sha256(encoded.encode()).hexdigest()


def encode_conversation_cursor(position: ConversationPagePosition, *, context: str) -> str:
    return encode_timestamp_cursor(position.updated_at, position.id, context=context, field="updated_at")


def decode_conversation_cursor(cursor: str, *, context: str) -> ConversationPagePosition:
    try:
        updated_at, row_id = decode_timestamp_cursor(cursor, context=context, field="updated_at")
    except ValueError as exc:
        raise ApiError(
            400, ErrorCode.CONVERSATION_CURSOR_INVALID, "Invalid or mismatched conversation cursor."
        ) from exc
    # conversations.updated_at is timestamptz: compare against the aware UTC instant.
    return ConversationPagePosition(as_utc_aware(updated_at), row_id)


def keyset_page(rows: Sequence[_Row], limit: int, *, context: str) -> tuple[list[_Row], str | None]:
    """Split a ``limit + 1`` read into the page and the cursor after its last row, newest ``(updated_at, id)`` first."""
    if len(rows) <= limit:
        return list(rows), None
    anchor = rows[limit - 1]
    return list(rows[:limit]), encode_conversation_cursor(
        ConversationPagePosition(anchor.updated_at, anchor.id), context=context
    )


def scoped_keyset_cursor(
    request: Request, principal: AuthenticatedPrincipal, *, scope: str, cursor: str | None
) -> tuple[str, ConversationPagePosition | None]:
    """The cursor context of a newest-first ``(updated_at, id)`` listing named by ``scope``, and the decoded cursor."""
    context = conversation_cursor_context(
        request, principal, scope=scope, filters=ConversationPageFilters(), visibility=None
    )
    return context, decode_conversation_cursor(cursor, context=context) if cursor is not None else None


def message_seq_cursor_context(request: Request, principal: AuthenticatedPrincipal, conversation_id: str) -> str:
    return conversation_cursor_context(
        request, principal, scope=f"messages:{conversation_id}", filters=ConversationPageFilters(), visibility=None
    )


def encode_message_seq_cursor(seq: int, *, context: str) -> str:
    return encode_keyset_cursor({"seq": str(seq)}, context=context, order=_SEQ_ORDER)


def decode_message_seq_cursor(cursor: str | None, *, context: str) -> int | None:
    """The ``seq`` after which the next message page starts; 400 for any other listing's cursor."""
    if cursor is None:
        return None
    try:
        seq = decode_keyset_cursor(cursor, context=context, order=_SEQ_ORDER, fields=("seq",))["seq"]
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched conversation cursor.") from exc
    if not (seq.isascii() and seq.isdigit()):
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched conversation cursor.")
    return int(seq)
