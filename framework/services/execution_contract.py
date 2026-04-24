"""Shared execution-part contract helpers.

AgentFlow persists tool and sub-agent execution lifecycle into
``conversation_parts`` as request/response pairs. This module keeps the
string contract explicit without introducing a second trajectory/event store.
"""

from framework.database.base import (
    EXECUTION_REQUEST_PART_TYPES,
    EXECUTION_REQUEST_TO_RESPONSE_PART_TYPE,
    EXECUTION_RESPONSE_PART_TYPES,
    is_execution_request_part_type,
    is_execution_response_part_type,
    response_part_type_for_request,
)

EXECUTION_RESPONSE_PART_ID_SUFFIX = "__response"

EXECUTION_KINDS = frozenset({"tool", "sub_agent"})
EXECUTION_REQUEST_PART_TYPE_BY_KIND = {
    "tool": "tool_request",
    "sub_agent": "sub_agent_request",
}
EXECUTION_RESPONSE_PART_TYPE_BY_KIND = {
    "tool": "tool_response",
    "sub_agent": "sub_agent_response",
}
EXECUTION_KIND_BY_REQUEST_PART_TYPE = {value: key for key, value in EXECUTION_REQUEST_PART_TYPE_BY_KIND.items()}
EXECUTION_KIND_BY_RESPONSE_PART_TYPE = {value: key for key, value in EXECUTION_RESPONSE_PART_TYPE_BY_KIND.items()}

PENDING_EXECUTION_STATUSES = frozenset({"queued", "running"})
TERMINAL_EXECUTION_STATUSES = frozenset({"completed", "failed", "cancelled"})
EXECUTION_STATUSES = PENDING_EXECUTION_STATUSES | TERMINAL_EXECUTION_STATUSES


def build_execution_response_part_id(call_id: str) -> str:
    """Return the deterministic response-row id for an execution call id."""
    if not call_id:
        raise ValueError("call_id is required")
    return f"{call_id}{EXECUTION_RESPONSE_PART_ID_SUFFIX}"


def request_part_type_for_kind(kind: str) -> str:
    """Return the request part type for a supported execution kind."""
    request_part_type = EXECUTION_REQUEST_PART_TYPE_BY_KIND.get(kind)
    if request_part_type is None:
        raise ValueError(f"Unsupported execution kind: {kind!r}")
    return request_part_type


def response_part_type_for_kind(kind: str) -> str:
    """Return the response part type for a supported execution kind."""
    response_part_type = EXECUTION_RESPONSE_PART_TYPE_BY_KIND.get(kind)
    if response_part_type is None:
        raise ValueError(f"Unsupported execution kind: {kind!r}")
    return response_part_type


def execution_kind_for_part_type(part_type: str) -> str:
    """Return ``tool`` or ``sub_agent`` for an execution request/response part type."""
    kind = EXECUTION_KIND_BY_REQUEST_PART_TYPE.get(part_type) or EXECUTION_KIND_BY_RESPONSE_PART_TYPE.get(part_type)
    if kind is None:
        raise ValueError(f"Unsupported execution part type: {part_type!r}")
    return kind


def is_pending_status(status: str | None) -> bool:
    return status in PENDING_EXECUTION_STATUSES


def is_terminal_status(status: str | None) -> bool:
    return status in TERMINAL_EXECUTION_STATUSES


def validate_execution_status(status: str | None) -> str | None:
    """Validate a conversation_parts execution status against the DB contract."""
    if status is None:
        return None
    if status not in EXECUTION_STATUSES:
        raise ValueError(f"Unsupported execution status: {status!r}")
    return status


def validate_request_response_pair(request_part_type: str, response_part_type: str) -> None:
    """Validate that a request/response part-type pair belongs to the same execution kind."""
    expected_response = response_part_type_for_request(request_part_type)
    if response_part_type != expected_response:
        raise ValueError(
            f"Execution response part_type {response_part_type!r} does not match "
            f"request part_type {request_part_type!r}; expected {expected_response!r}"
        )


__all__ = [
    "EXECUTION_KIND_BY_REQUEST_PART_TYPE",
    "EXECUTION_KIND_BY_RESPONSE_PART_TYPE",
    "EXECUTION_KINDS",
    "EXECUTION_REQUEST_PART_TYPE_BY_KIND",
    "EXECUTION_REQUEST_PART_TYPES",
    "EXECUTION_REQUEST_TO_RESPONSE_PART_TYPE",
    "EXECUTION_RESPONSE_PART_ID_SUFFIX",
    "EXECUTION_RESPONSE_PART_TYPE_BY_KIND",
    "EXECUTION_RESPONSE_PART_TYPES",
    "EXECUTION_STATUSES",
    "PENDING_EXECUTION_STATUSES",
    "TERMINAL_EXECUTION_STATUSES",
    "build_execution_response_part_id",
    "execution_kind_for_part_type",
    "is_execution_request_part_type",
    "is_execution_response_part_type",
    "is_pending_status",
    "is_terminal_status",
    "request_part_type_for_kind",
    "response_part_type_for_kind",
    "response_part_type_for_request",
    "validate_execution_status",
    "validate_request_response_pair",
]
