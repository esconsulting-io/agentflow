"""Validation for the conversation list's query-string filters."""

from __future__ import annotations

from app.api_errors import ApiError
from framework.error_codes import ErrorCode
from framework.identity.principal import parse_canonical_principal_id
from framework.utils.validation import is_unpadded_str


def validate_context_ref_filter_value(
    *,
    query_param_name: str,
    value: str | None,
    max_chars: int,
) -> str | None:
    if value is None:
        return None
    if not value:
        raise ApiError(400, ErrorCode.BAD_REQUEST, f"{query_param_name} cannot be empty.")
    if not is_unpadded_str(value):
        raise ApiError(400, ErrorCode.BAD_REQUEST, f"{query_param_name} cannot include leading or trailing whitespace.")
    if len(value) > max_chars:
        raise ApiError(400, ErrorCode.BAD_REQUEST, f"{query_param_name} is too long.")
    return value


def validate_owner_user_ids_filter(owner_user_ids: str | None) -> list[str] | None:
    if owner_user_ids is None:
        return None
    values = [value.strip() for value in owner_user_ids.split(",")]
    if not values or any(not value for value in values):
        raise ApiError(400, ErrorCode.BAD_REQUEST, "owner_user_ids must contain canonical principal IDs")
    try:
        for value in values:
            parse_canonical_principal_id(value)
    except ValueError as exc:
        raise ApiError(400, ErrorCode.BAD_REQUEST, "owner_user_ids must contain canonical principal IDs") from exc
    return values
