"""Validation for the conversation list's query-string filters."""

from __future__ import annotations

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.utils.principal_ref import parse_canonical_principal_id
from agentflow_core.utils.validation import is_unpadded_str


def validate_context_ref_filter_value(
    *,
    query_param_name: str,
    value: str | None,
    max_chars: int,
) -> str | None:
    if value is None:
        return None
    if not value:
        raise ApiError(400, ErrorCode.CONVERSATION_FILTER_INVALID, f"{query_param_name} cannot be empty.")
    if not is_unpadded_str(value):
        raise ApiError(
            400,
            ErrorCode.CONVERSATION_FILTER_INVALID,
            f"{query_param_name} cannot include leading or trailing whitespace.",
        )
    if len(value) > max_chars:
        raise ApiError(400, ErrorCode.CONVERSATION_FILTER_INVALID, f"{query_param_name} is too long.")
    return value


def validate_owner_user_ids_filter(owner_user_ids: str | None) -> list[str] | None:
    if owner_user_ids is None:
        return None
    values = [value.strip() for value in owner_user_ids.split(",")]
    if not values or any(not value for value in values):
        raise ApiError(
            400, ErrorCode.CONVERSATION_OWNER_FILTER_INVALID, "owner_user_ids must contain canonical principal IDs"
        )
    try:
        for value in values:
            parse_canonical_principal_id(value)
    except ValueError as exc:
        raise ApiError(
            400, ErrorCode.CONVERSATION_OWNER_FILTER_INVALID, "owner_user_ids must contain canonical principal IDs"
        ) from exc
    return values


CONTEXT_REF_FILTER_SHORT_MAX_CHARS = 64
CONTEXT_REF_FILTER_ID_MAX_CHARS = 255


def conversation_context_ref_filter(
    *,
    ref_system: str | None,
    ref_type: str | None,
    ref_id: str | None,
    relationship: str | None,
) -> dict[str, str] | None:
    validated_ref_system = validate_context_ref_filter_value(
        query_param_name="context_ref_system",
        value=ref_system,
        max_chars=CONTEXT_REF_FILTER_SHORT_MAX_CHARS,
    )
    validated_ref_type = validate_context_ref_filter_value(
        query_param_name="context_ref_type",
        value=ref_type,
        max_chars=CONTEXT_REF_FILTER_SHORT_MAX_CHARS,
    )
    validated_ref_id = validate_context_ref_filter_value(
        query_param_name="context_ref_id",
        value=ref_id,
        max_chars=CONTEXT_REF_FILTER_ID_MAX_CHARS,
    )
    validated_relationship = validate_context_ref_filter_value(
        query_param_name="context_ref_relationship",
        value=relationship,
        max_chars=CONTEXT_REF_FILTER_SHORT_MAX_CHARS,
    )
    if (
        validated_ref_system is None
        and validated_ref_type is None
        and validated_ref_id is None
        and validated_relationship is None
    ):
        return None

    if validated_ref_system is None or validated_ref_type is None or validated_ref_id is None:
        message = "context_ref_system, context_ref_type, and context_ref_id must be provided together."
        raise ApiError(400, ErrorCode.CONVERSATION_CONTEXT_FILTER_INCOMPLETE, message)

    context_ref_filter = {
        "ref_system": validated_ref_system,
        "ref_type": validated_ref_type,
        "ref_id": validated_ref_id,
    }
    if validated_relationship is not None:
        context_ref_filter["relationship"] = validated_relationship
    return context_ref_filter


def validate_owner_user_id_filter(owner_user_id: str | None) -> str | None:
    if owner_user_id is None:
        return None
    try:
        return parse_canonical_principal_id(owner_user_id).user_id
    except ValueError as exc:
        raise ApiError(
            400, ErrorCode.CONVERSATION_OWNER_FILTER_INVALID, "owner_user_id must be a canonical principal ID"
        ) from exc
