"""Shared execution-part contract helpers.

AgentFlow persists tool and sub-agent execution lifecycle into
``conversation_parts`` as request/response pairs. This module keeps the
string contract explicit without introducing a second trajectory/event store.
"""

from collections.abc import Mapping
from enum import Enum
import hashlib
from typing import Any, Literal


class RootTurnAuthorityLost(RuntimeError):
    """The supplied owner no longer has authority for this root turn."""


# Persisted execution intents must retain their wire names across rolling deployments.
HANDLER_COMPLETE_EXECUTION_PART = "complete_execution_part"
HANDLER_RECORD_AGENT_TEXT_SEGMENT = "record_text_segment"
HANDLER_RECORD_AGENT_REASONING_SEGMENT = "record_reasoning_segment"

ToolOperation = Literal["read", "write", "egress"]

# ``extra_metadata`` key of a tool call's request row: the argument values the framework filled into that call
# (applied locks, the label of each bound system value, and resolved model, council-models and reasoning-effort
# defaults), as they were when it ran.
FILLED_ARGUMENTS_KEY = "filled_arguments"

# Internal sidecar on tool messages whose content is a compact cached-result
# summary. Hydration retention must not replace the summary because it carries
# the durable cache reference; the LLM layer strips this sidecar before dispatch.
CACHED_TOOL_RESULT_KEY = "cached_tool_result"
TRUNCATED_TOOL_RESULT_TYPE = "tool_result_truncated_preview"

# === HEADLESS CONVERSATION ORIGINS ===

# Conversation origin types for turns with no live human client: platform
# background jobs (``system_chat``, e.g. day-at-a-glance) and headless agent
# runs (``agent_chat``, an agent invoked by a scheduler or a service, owning a
# conversation only so its parts, run row and artifacts persist). They are
# separate types so a client can list one without the other.
#
# The rest of the origin-type vocabulary — the full set, the ``Literal`` and the
# filter validators — lives in ``framework.database.base``. These two names and
# their derived set live on this low, dependency-free module so
# ``framework.context.tool_context`` can read them: importing
# ``framework.database.base`` there re-enters the observability layer through
# the database package and cycles back into a half-initialized tool_context.
SYSTEM_CHAT_ORIGIN_TYPE = "system_chat"
AGENT_CHAT_ORIGIN_TYPE = "agent_chat"

# These turns cannot answer an approval or question prompt in-turn, their
# kickoff message is machine-authored (so no memory write by default), and they
# are excluded from conversation recall and past-conversation search.
NON_INTERACTIVE_ORIGIN_TYPES = frozenset({SYSTEM_CHAT_ORIGIN_TYPE, AGENT_CHAT_ORIGIN_TYPE})
NON_INTERACTIVE_ORIGIN_TYPE_FILTER = ",".join(sorted(NON_INTERACTIVE_ORIGIN_TYPES))


# === CALL TRACKING ===


class ExecutionType(str, Enum):
    """Simple call type identification."""

    AGENT = "agent"  # Agent execution
    SUB_AGENT = "sub_agent"  # Sub-agent execution
    TOOL = "tool"  # Tool execution
    SUB_TOOL = "sub_tool"  # Sub-tool execution


ERROR_CLASSIFICATION_KEYS = (
    "error_source",
    "error_category",
    "retryable",
    "provider",
    "model",
    "retry_after_seconds",
    "request_id",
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
EXECUTION_REQUEST_TO_RESPONSE_PART_TYPE = {
    request_part_type: EXECUTION_RESPONSE_PART_TYPE_BY_KIND[kind]
    for kind, request_part_type in EXECUTION_REQUEST_PART_TYPE_BY_KIND.items()
}
EXECUTION_REQUEST_PART_TYPES = frozenset(EXECUTION_REQUEST_TO_RESPONSE_PART_TYPE)
EXECUTION_RESPONSE_PART_TYPES = frozenset(EXECUTION_RESPONSE_PART_TYPE_BY_KIND.values())
EXECUTION_KIND_BY_REQUEST_PART_TYPE = {value: key for key, value in EXECUTION_REQUEST_PART_TYPE_BY_KIND.items()}
EXECUTION_KIND_BY_RESPONSE_PART_TYPE = {value: key for key, value in EXECUTION_RESPONSE_PART_TYPE_BY_KIND.items()}

PENDING_EXECUTION_STATUSES = frozenset({"queued", "running"})
TERMINAL_EXECUTION_STATUSES = frozenset({"completed", "failed", "cancelled"})
EXECUTION_STATUSES = PENDING_EXECUTION_STATUSES | TERMINAL_EXECUTION_STATUSES

TERMINAL_OUTCOME_APPROVAL_DENIED = "approval_denied"
TERMINAL_OUTCOME_APPROVAL_TIMEOUT = "approval_timeout"
TERMINAL_OUTCOME_QUESTION_ANSWERED = "question_answered"
TERMINAL_OUTCOME_QUESTION_TIMEOUT = "question_timeout"
TERMINAL_OUTCOME_USER_STOPPED = "user_stopped"
TERMINAL_OUTCOME_BLOCKED = "blocked"
TERMINAL_OUTCOME_EXECUTION_TIMEOUT = "execution_timeout"
TERMINAL_OUTCOME_INCOMPLETE = "incomplete"
TERMINAL_DETAIL_KEYS = ("stop_reason", "truncated", "max_turns", "turns", "finish_reason")

TERMINAL_OUTCOMES = frozenset(
    {
        TERMINAL_OUTCOME_APPROVAL_DENIED,
        TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
        TERMINAL_OUTCOME_QUESTION_ANSWERED,
        TERMINAL_OUTCOME_QUESTION_TIMEOUT,
        TERMINAL_OUTCOME_USER_STOPPED,
        TERMINAL_OUTCOME_BLOCKED,
        TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
        TERMINAL_OUTCOME_INCOMPLETE,
    }
)


def execution_status_for_terminal_outcome(outcome: str | None) -> str | None:
    """Return the persisted execution status implied by a terminal outcome."""
    validated = validate_terminal_outcome(outcome)
    if validated is None:
        return None
    if validated in {TERMINAL_OUTCOME_USER_STOPPED, TERMINAL_OUTCOME_BLOCKED}:
        return "cancelled"
    if validated in {TERMINAL_OUTCOME_EXECUTION_TIMEOUT, TERMINAL_OUTCOME_INCOMPLETE}:
        return "failed"
    return "completed"


def build_terminal_agent_text_part_id(conversation_id: str, call_id: str, status: str) -> str:
    """Identify one root fallback marker; cancellation replay grants only this exact target."""
    if status not in {"cancelled", "failed"}:
        raise ValueError("Terminal text status must be cancelled or failed")
    return f"seg_terminal_{status}_" + build_execution_part_id(conversation_id, call_id)[3:]


def build_execution_part_id(conversation_id: str, call_id: str | None) -> str:
    """Return the request-row id of one execution call in one conversation.

    ``call_id`` is the provider's tool-call id for tools and sub-agents, and providers only keep those unique within
    a conversation (scripted providers and several open-weight models repeat them across conversations). The row id
    is therefore derived from both, while ``call_id`` keeps the provider value for parent/root linkage and display.
    Migration ``0275_conversation_scoped_execution_part_ids`` computes the same digest in SQL.
    """
    if not conversation_id:
        raise ValueError("conversation_id is required")
    if not call_id:
        raise ValueError("call_id is required")
    digest = hashlib.sha256(f"{conversation_id}\n{call_id}".encode()).hexdigest()
    return f"xp_{digest[:32]}"


def build_execution_response_part_id(request_part_id: str) -> str:
    """Return the deterministic response-row id for an execution request-row id."""
    if not request_part_id:
        raise ValueError("request_part_id is required")
    return f"{request_part_id}{EXECUTION_RESPONSE_PART_ID_SUFFIX}"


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


def is_execution_request_part_type(part_type: str | None) -> bool:
    return part_type is not None and part_type in EXECUTION_REQUEST_PART_TYPES


def is_execution_response_part_type(part_type: str | None) -> bool:
    return part_type is not None and part_type in EXECUTION_RESPONSE_PART_TYPES


def response_part_type_for_request(part_type: str) -> str:
    response_part_type = EXECUTION_REQUEST_TO_RESPONSE_PART_TYPE.get(part_type)
    if response_part_type is None:
        raise ValueError(f"Unsupported execution request part type: {part_type}")
    return response_part_type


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


def validate_terminal_outcome(outcome: str | None) -> str | None:
    """Validate a terminal outcome exactly; callers own choosing the value."""
    if outcome is None:
        return None
    if outcome not in TERMINAL_OUTCOMES:
        raise ValueError(f"Unsupported terminal outcome: {outcome!r}")
    return outcome


def validate_terminal_outcome_status(outcome: str, status: str | None) -> str:
    """Validate that a terminal outcome/status pair is internally consistent."""
    validated_outcome = validate_terminal_outcome(outcome)
    expected_status = execution_status_for_terminal_outcome(validated_outcome)
    if expected_status is None:
        raise ValueError(f"Unsupported terminal outcome: {outcome!r}")
    validated_status = validate_execution_status(status)
    if validated_status != expected_status:
        raise ValueError(
            f"execution_status {status!r} does not match terminal_outcome {outcome!r}; expected {expected_status!r}"
        )
    return expected_status


def terminal_outcome_from_metadata(metadata: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    """Return the validated ``(terminal_outcome, execution_status)`` pair carried by event metadata.

    Returns ``(None, None)`` when the metadata carries no terminal outcome.
    When the outcome is present without an explicit ``execution_status``, the
    status implied by the outcome is returned. Raises ``ValueError`` on
    malformed values or outcome/status mismatches.
    """
    raw_outcome = metadata.get("terminal_outcome") if metadata else None
    if raw_outcome is None:
        return None, None
    if not isinstance(raw_outcome, str):
        raise ValueError("terminal_outcome must be a string")
    validate_terminal_outcome(raw_outcome)
    raw_status = metadata.get("execution_status") if metadata else None
    if raw_status is None:
        return raw_outcome, execution_status_for_terminal_outcome(raw_outcome)
    if not isinstance(raw_status, str):
        raise ValueError("execution_status must be a string")
    return raw_outcome, validate_terminal_outcome_status(raw_outcome, raw_status)


def validate_request_response_pair(request_part_type: str, response_part_type: str) -> None:
    """Validate that a request/response part-type pair belongs to the same execution kind."""
    expected_response = response_part_type_for_request(request_part_type)
    if response_part_type != expected_response:
        raise ValueError(
            f"Execution response part_type {response_part_type!r} does not match "
            f"request part_type {request_part_type!r}; expected {expected_response!r}"
        )


__all__ = [
    "RootTurnAuthorityLost",
    "HANDLER_COMPLETE_EXECUTION_PART",
    "HANDLER_RECORD_AGENT_REASONING_SEGMENT",
    "HANDLER_RECORD_AGENT_TEXT_SEGMENT",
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
    "execution_status_for_terminal_outcome",
    "PENDING_EXECUTION_STATUSES",
    "TERMINAL_EXECUTION_STATUSES",
    "TERMINAL_OUTCOME_APPROVAL_DENIED",
    "TERMINAL_OUTCOME_APPROVAL_TIMEOUT",
    "TERMINAL_OUTCOME_BLOCKED",
    "TERMINAL_OUTCOME_EXECUTION_TIMEOUT",
    "TERMINAL_OUTCOME_INCOMPLETE",
    "TERMINAL_OUTCOME_QUESTION_ANSWERED",
    "TERMINAL_OUTCOME_QUESTION_TIMEOUT",
    "TERMINAL_OUTCOME_USER_STOPPED",
    "TERMINAL_OUTCOMES",
    "build_execution_part_id",
    "build_terminal_agent_text_part_id",
    "build_execution_response_part_id",
    "execution_kind_for_part_type",
    "is_execution_request_part_type",
    "is_execution_response_part_type",
    "is_pending_status",
    "is_terminal_status",
    "request_part_type_for_kind",
    "response_part_type_for_kind",
    "response_part_type_for_request",
    "terminal_outcome_from_metadata",
    "validate_execution_status",
    "validate_terminal_outcome",
    "validate_terminal_outcome_status",
    "validate_request_response_pair",
]
