"""Versioned, query-bound cursors. Authorization is repeated before decoding."""

from dataclasses import asdict
import hashlib
import json

from fastapi import Request

from app.api_errors import ApiError
from framework.conversation_visibility import ConversationReadVisibility
from framework.database.conversation_pages import ConversationPageFilters, ConversationPagePosition
from framework.error_codes import ErrorCode
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.identity.principal import AuthenticatedPrincipal
from framework.listing_cursor import decode_timestamp_cursor, encode_timestamp_cursor
from framework.utils.datetime_utils import as_utc_aware

_ORDER = "updated_at:desc,id:desc"


def conversation_cursor_context(
    request: Request,
    principal: AuthenticatedPrincipal,
    *,
    scope: str,
    filters: ConversationPageFilters,
    visibility: ConversationReadVisibility | None,
) -> str:
    filter_values = asdict(filters)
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
        raise ApiError(400, ErrorCode.BAD_REQUEST, "Invalid or mismatched conversation cursor.") from exc
    # conversations.updated_at is timestamptz: compare against the aware UTC instant.
    return ConversationPagePosition(as_utc_aware(updated_at), row_id)
