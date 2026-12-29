"""Classify root chat errors for user-facing agent chat UI.

The chat transport already exposes stable ``error_type`` and ``error_message``
fields. This module adds a small optional contract that lets clients render
clear, user-facing error states without showing raw provider diagnostics.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any, Literal, NotRequired, TypedDict, get_args

from agentflow_core.connections.requirements import CONNECTION_REQUIRED_ERROR_TYPE, MissingConnectionReason
from agentflow_core.exceptions import ToolError
from agentflow_core.execution_contract import ERROR_CLASSIFICATION_KEYS
from agentflow_core.llm.providers import errors as provider_errors
from agentflow_core.llm.retry_manager import provider_retry_after_seconds
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.utils.json_types import JsonObject

AgentChatErrorCategory = Literal[
    "access_denied",
    "agent_rate_limit",
    "budget_enforcement",
    "charge_unknown",
    "database_capacity",
    "generation_failed",
    "internal_error",
    "model_policy",
    "network",
    "not_found",
    "persistence_failure",
    "provider_auth",
    "provider_payment_required",
    "provider_rate_limit",
    "provider_rejected_request",
    "provider_safety_policy",
    "provider_timeout",
    "provider_unavailable",
    "request_cancelled",
    "request_coordination",
    "request_too_large",
    "required_context",
    "response_format",
    "run_budget",
    "session_expired",
    "stream_parse",
    "tenant_budget",
    "tool_approval",
    "tool_auth",
    "tool_configuration",
    "tool_failure",
    "tool_rate_limit",
    "tool_unavailable",
    "tool_validation",
    "user_budget",
    "validation_error",
]
AGENT_CHAT_ERROR_CATEGORIES: frozenset[str] = frozenset(get_args(AgentChatErrorCategory))


class AgentChatErrorClassification(TypedDict):
    """The public classification fields :func:`classify_agent_chat_error` adds to a root chat error."""

    error_source: str
    error_category: AgentChatErrorCategory
    retryable: bool
    user_message: NotRequired[str]
    provider: NotRequired[str]
    model: NotRequired[str]
    retry_after_seconds: NotRequired[int]
    request_id: NotRequired[str]


_DOMAIN_OPERATION_CATEGORIES: dict[str, AgentChatErrorCategory] = {
    "DomainOperationError.invalid_request": "validation_error",
    "DomainOperationError.access_denied": "access_denied",
    "DomainOperationError.not_found": "not_found",
    "DomainOperationError.conflict": "validation_error",
    "DomainOperationError.validation": "validation_error",
    "DomainOperationError.capacity": "agent_rate_limit",
    "DomainOperationError.unavailable": "internal_error",
}


STRUCTURED_ERROR_INFO_KEYS = ("tool_name", "tool_display_name", "inputs", "details")
DATABASE_BUSY_MESSAGE = "We're temporarily unable to complete your request. Please try again in a moment."
PLATFORM_SECRET_UNAVAILABLE_MESSAGE = "Platform credentials are temporarily unavailable. Retry shortly."
PLATFORM_SECRET_RETRY_AFTER_SECONDS = 30
PROMPT_CONFIG_UNAVAILABLE_MESSAGE = "Prompt configuration is temporarily unavailable. Retry shortly."
GENERATED_CONTENT_FAILURE_USER_MESSAGE = (
    "I couldn't create a valid result after trying to correct it. Please try again."
)
NO_CHAT_MODEL_MESSAGE = (
    "No chat model is available for this request. An admin can add a provider key or enable a model in Model Access."
)
# A pricing refusal happens before dispatch: nothing was sent, nothing charged.
_MODEL_PRICING_USER_MESSAGES = {
    "ModelPricingMissingError": (
        "This model has no active price list, so AgentFlow cannot bill the request and did not send it. "
        "Choose another model, or ask an admin to publish its rate card."
    ),
}
STREAM_FAILURE_REASONS = {
    provider_errors.ProviderStreamInterruptedError.__name__: "The provider stream was interrupted.",
    provider_errors.ProviderStreamTruncatedError.__name__: "The provider stream ended without a completion marker.",
    provider_errors.ProviderStreamGenerationError.__name__: "The provider reported an error during generation.",
    provider_errors.ProviderStreamPayloadError.__name__: "The provider returned an invalid stream event.",
}

# Accounting failures whose request may already have been sent and charged: the
# provider omitted its charge or usage, or AgentFlow could not record it. Distinct
# from a pre-dispatch policy refusal, because money may have moved. The generic
# accounting error is included because most of its raises follow dispatch; for the
# few that precede it, "possibly charged" is the safe reading.
_CHARGE_UNKNOWN_ERROR_TYPES = frozenset(
    {
        "ProviderChargeUnknownError",
        "ProviderCostReceiptMissingError",
        "ProviderBillableUsageMissingError",
        "StreamTokenCountingError",
        "LLMUsageAccountingError",
        provider_errors.ProviderAcceptedStreamError.__name__,
        *STREAM_FAILURE_REASONS,
    }
)
_CHARGE_UNKNOWN_USER_MESSAGE = (
    "AgentFlow could not confirm what this request cost, so it is treated as possibly charged and its "
    "budget hold stays in place."
)
GENERATED_CONTENT_FAILURE_USER_MESSAGE = (
    "I couldn't create a valid result after trying to correct it. Please try again."
)
TOOL_FAILURE_USER_MESSAGE = "The tool couldn't complete the request. Please try again."
PROMPT_CONFIG_RETRY_AFTER_SECONDS = 1
# Every reasoning rejection the resolver and the dispatch-time clamp raise. The
# message already names the model and the supported alternative, so it is shown
# verbatim rather than replaced by canned wording — but it must never reach the
# user as a bare ``internal_error``.
REASONING_ERROR_TYPE = "ReasoningNotSupportedError"
REASONING_BUDGET_TOO_LARGE_MESSAGE = (
    "The reasoning budget leaves no room for the model's answer. Increase max tokens or lower the reasoning budget."
)
RESPONSES_API_REQUIRED_ERROR_TYPE = "ResponsesAPIRequiredError"

# Error types whose root cause is "the request no longer fits the model's
# context window." ``HistoryBudgetExceeded`` is the agent's own pre-flight
# trim giving up; ``ContextWindowExceededError`` is the provider rejecting an
# oversized request, which otherwise reaches the user as a raw provider string.
# Both deserve the same actionable guidance.
_CONTEXT_WINDOW_ERROR_TYPES = {
    "HistoryBudgetExceeded",
    "ContextWindowExceededError",
}

# Mirrors the inline ``HistoryBudgetExceeded`` recovery wording in
# ``Agent.chat`` so every context-window failure surfaces the same fix.
_CONTEXT_WINDOW_USER_MESSAGE = (
    "The conversation is too large for the model's context window. "
    "Try a smaller query, add a row limit, or use a model with a larger context window."
)
_APPROVAL_USER_MESSAGES = {
    "APPROVAL_TIMEOUT": (
        "The tool approval request timed out with no response. Retrying re-enters the same approval queue "
        "and will wait again — ask the user to approve it, or continue without this tool."
    ),
    "APPROVAL_CANCELLED": (
        "The tool approval request was cancelled. Confirm whether the action should proceed before trying again."
    ),
    "APPROVAL_ORPHANED": (
        "The tool approval request lost its approver context. Start a fresh request before trying again."
    ),
    "APPROVAL_DENIED": "The tool approval request was denied. Do not retry unless the approval decision changes.",
}
_APPROVAL_ERROR_TYPES = frozenset(_APPROVAL_USER_MESSAGES) | {
    "APPROVAL_INVALID_STATUS",
    "APPROVAL_ARGUMENT_VALIDATION",
    "HEADLESS_USER_INTERACTION_REQUIRED",
}

_PROVIDER_RATE_LIMIT_TYPES = {
    "ProviderRateLimitError",
    "RateLimitError",
    "provider_rate_limit",
    "provider_quota_exceeded",
}
_PROVIDER_TIMEOUT_TYPES = {
    "ProviderTimeoutError",
    "Timeout",
    "StreamIdleTimeout",
    "provider_timeout",
}
_PROVIDER_UNAVAILABLE_TYPES = {
    "ProviderConnectionError",
    "ProviderUnavailableError",
    "APIConnectionError",
    "ServiceUnavailableError",
    "InternalServerError",
    "provider_unavailable",
}
_PROVIDER_AUTH_TYPES = {
    "ProviderAuthenticationError",
    "AuthenticationError",
    "PermissionDeniedError",
    "provider_auth",
    "provider_api_key",
}
_PROVIDER_REQUEST_TYPES = {
    "ProviderRequestError",
    "ProviderRequestNotSent",
    "BadRequestError",
    "NotFoundError",
    "ContextWindowExceededError",
    "provider_rejected_request",
}
_PROVIDER_PAYMENT_ERROR_TYPES = {"insufficient_quota", "payment_required"}
_PROVIDER_PAYMENT_ERROR_CODES = {"credit_balance_exhausted", "insufficient_quota"}
_PROVIDER_SAFETY_TYPES = {
    "ContentPolicyError",
    "SafetyPolicyError",
    "provider_safety_policy",
}
_PROVIDER_ERROR_TYPES = (
    _PROVIDER_RATE_LIMIT_TYPES
    | _PROVIDER_TIMEOUT_TYPES
    | _PROVIDER_UNAVAILABLE_TYPES
    | _PROVIDER_AUTH_TYPES
    | _PROVIDER_REQUEST_TYPES
    | _PROVIDER_SAFETY_TYPES
)
_TOOL_WRAPPER_ERROR_TYPES = frozenset({"ToolError", "ToolExecutionError"})
_TOOL_ERROR_CATEGORY_BY_TYPE: dict[str, AgentChatErrorCategory] = {
    "CONFIGURATION_ERROR": "tool_configuration",
    "INTEGRATION_NOT_CONFIGURED": "tool_configuration",
    "YOUTUBE_API_KEY_MISSING": "tool_configuration",
    "GRAPHQL_AUTH_ERROR": "tool_auth",
    "MCP_AUTH_REQUIRED": "tool_auth",
    "MCP_REAUTH_REQUIRED": "tool_auth",
    "CONNECTION_REQUIRED": "tool_auth",
    "RATE_LIMITED": "tool_rate_limit",
    "ToolNotFoundError": "tool_unavailable",
    "VALIDATION": "tool_validation",
    "INVALID_ARGUMENT": "tool_validation",
}


def _specific_tool_error_type(exc: ToolError) -> str | None:
    if isinstance(exc.error_type, str) and exc.error_type and exc.error_type not in _TOOL_WRAPPER_ERROR_TYPES:
        return exc.error_type
    return None


def _message_key(value: Any) -> str:
    return str(value or "").lower().replace("-", "_").replace(" ", "_")


def _clean_string(value: Any, *, max_chars: int = 256) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return redact_text(value, max_chars=max_chars)


def _clean_retry_after(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _extract_provider_and_model(
    exc: BaseException | None, provider: str | None, model: str | None
) -> tuple[str | None, str | None]:
    raw_provider = provider
    raw_model = model

    if exc is not None:
        raw_provider = raw_provider or getattr(exc, "provider", None) or getattr(exc, "llm_provider", None)
        raw_provider = raw_provider or getattr(exc, "custom_llm_provider", None)
        raw_model = raw_model or getattr(exc, "model", None) or getattr(exc, "model_name", None)

    clean_provider = _clean_string(raw_provider)
    clean_model = _clean_string(raw_model)
    if clean_provider is None and clean_model and "/" in clean_model:
        maybe_provider, _ = clean_model.split("/", 1)
        clean_provider = _clean_string(maybe_provider)
    return clean_provider, clean_model


def _source_for_category(category: str) -> str:
    if category.startswith("provider_"):
        return "provider"
    if category.startswith("tool_"):
        return "tool"
    if category in {"session_expired", "access_denied"}:
        return "auth"
    return "agentflow"


def _default_retryable(category: str) -> bool:
    return category in {
        "provider_rate_limit",
        "provider_timeout",
        "provider_unavailable",
        "agent_rate_limit",
        "tool_rate_limit",
        "tool_failure",
        "persistence_failure",
        "database_capacity",
        "network",
        "stream_parse",
        "internal_error",
        "response_format",
        "generation_failed",
        "required_context",
        "request_coordination",
    }


def _category_from_status(status_code: int | None) -> AgentChatErrorCategory | None:
    if status_code == 401:
        return "session_expired"
    if status_code == 403:
        return "access_denied"
    if status_code == 404:
        return "not_found"
    if status_code == 413:
        return "request_too_large"
    if status_code == 429:
        return "agent_rate_limit"
    if status_code is not None and status_code >= 500:
        return "internal_error"
    return None


def _category_from_platform_error_type(error_type: str) -> AgentChatErrorCategory | None:
    """Categories for AgentFlow's own budget, policy, coordination and validation errors."""
    if error_type in {"RunBudgetReached", "run_budget_reached"}:
        return "run_budget"
    if error_type in {"BudgetLimitReached", "budget_limit_reached"}:
        return "tenant_budget"
    if error_type in {"UserBudgetLimitReached", "user_budget_limit_reached"}:
        return "user_budget"
    if error_type == "BudgetEnforcementUnavailable":
        # Fail-closed admission: no provider call can dispatch until an operator restores the budget authority.
        # Same category the HTTP handler in app/asgi.py reports for this exception.
        return "budget_enforcement"
    if error_type in {"LLMRateLimitExceeded", "llm_rate_limit_exceeded"}:
        return "agent_rate_limit"
    if error_type == "ReasoningBudgetTooLargeError":
        return "validation_error"
    if (
        error_type
        in {
            "TenantModelPolicyError",
            "NoChatModelError",
            "tenant_model_policy_violation",
            REASONING_ERROR_TYPE,
            RESPONSES_API_REQUIRED_ERROR_TYPE,
        }
        or error_type in _MODEL_PRICING_USER_MESSAGES
    ):
        return "model_policy"
    if error_type in _CHARGE_UNKNOWN_ERROR_TYPES:
        return "charge_unknown"
    if error_type == "DatabaseBusyError":
        return "database_capacity"
    if error_type == "RequestLockUnavailable":
        return "request_coordination"
    if error_type in {"PromptConfigReadTimeout", "PlatformSecretUnavailable"}:
        return "required_context"
    if error_type == "HistoryBudgetExceeded":
        return "request_too_large"
    if error_type in {"OperationCancelled", "CancelledError"}:
        return "request_cancelled"
    if error_type in _APPROVAL_ERROR_TYPES:
        return "tool_approval"
    if error_type in {"VALIDATION_ERROR", "ToolValidationError", "ResourceCompositionError"}:
        return "validation_error"
    if error_type == "ResponseFormatValidationError":
        return "response_format"
    if error_type in {"GeneratedContentValidationError", "ArtifactPresentationContractError"}:
        return "generation_failed"
    if error_type == "ToolDraftValidationUnavailableError":
        return "tool_unavailable"
    return None


def _category_from_provider_error_type(
    error_type: str, normalized_message: str, status_code: int | None
) -> AgentChatErrorCategory | None:
    """Categories for model-provider errors and domain operations, checked after platform errors."""
    if error_type in _PROVIDER_RATE_LIMIT_TYPES:
        return "provider_rate_limit"
    if error_type in _PROVIDER_TIMEOUT_TYPES:
        return "provider_timeout"
    if error_type in _PROVIDER_UNAVAILABLE_TYPES:
        return "provider_unavailable"
    if error_type in _PROVIDER_AUTH_TYPES:
        return "provider_auth"
    domain_category = _DOMAIN_OPERATION_CATEGORIES.get(error_type)
    if domain_category is not None:
        return domain_category
    if error_type == "ConversationAccessDenied":
        return "not_found"

    if error_type in {"APIError", "ProviderRequestError"} and status_code == 402:
        return "provider_payment_required"
    if error_type in _PROVIDER_SAFETY_TYPES or (
        error_type in _PROVIDER_ERROR_TYPES
        and (
            "safety" in normalized_message
            or "content_policy" in normalized_message
            or "policy_violation" in normalized_message
        )
    ):
        return "provider_safety_policy"
    if error_type in _PROVIDER_REQUEST_TYPES:
        return "provider_rejected_request"
    return None


def _category_from_tool_error_type(
    error_type: str,
    normalized_message: str,
    *,
    structured_tool_error: bool,
    transported_error_type: bool,
) -> AgentChatErrorCategory | None:
    """Categories for tool and persistence failures, checked after provider errors."""
    if structured_tool_error:
        if error_type in _TOOL_WRAPPER_ERROR_TYPES:
            return "tool_failure"
        return _TOOL_ERROR_CATEGORY_BY_TYPE.get(error_type, "tool_failure")
    if transported_error_type and error_type in _TOOL_WRAPPER_ERROR_TYPES:
        return "tool_failure"
    if transported_error_type and error_type in {
        "ToolNotFoundError",
        "MCP_AUTH_REQUIRED",
        "MCP_REAUTH_REQUIRED",
        "CONNECTION_REQUIRED",
    }:
        return _TOOL_ERROR_CATEGORY_BY_TYPE[error_type]
    if error_type in {"PersistenceError", "PersistenceFailure"} or "could_not_save" in normalized_message:
        return "persistence_failure"
    return None


def _category_from_error(
    error_type: str,
    error_message: str,
    status_code: int | None,
    *,
    structured_tool_error: bool = False,
    transported_error_type: bool = False,
    prefer_status_code: bool = False,
) -> AgentChatErrorCategory:
    normalized_message = _message_key(error_message)

    if prefer_status_code and (status_category := _category_from_status(status_code)):
        return status_category

    return (
        _category_from_platform_error_type(error_type)
        or _category_from_provider_error_type(error_type, normalized_message, status_code)
        or _category_from_tool_error_type(
            error_type,
            normalized_message,
            structured_tool_error=structured_tool_error,
            transported_error_type=transported_error_type,
        )
        or _category_from_status(status_code)
        or "internal_error"
    )


def _category_from_provider_failure(exc: BaseException | None) -> AgentChatErrorCategory | None:
    if exc is None:
        return None
    provider_error_type = getattr(exc, "provider_error_type", None)
    provider_error_code = getattr(exc, "provider_error_code", None)
    if (isinstance(provider_error_type, str) and provider_error_type in _PROVIDER_PAYMENT_ERROR_TYPES) or (
        isinstance(provider_error_code, str) and provider_error_code in _PROVIDER_PAYMENT_ERROR_CODES
    ):
        return "provider_payment_required"
    return None


def _effective_error_type(error_type: str | None, exc: BaseException | None) -> tuple[str, bool]:
    """Return the error type to classify and whether it was transported from an earlier boundary."""
    if isinstance(exc, ToolError) and (not error_type or error_type in _TOOL_WRAPPER_ERROR_TYPES):
        return _specific_tool_error_type(exc) or type(exc).__name__, False
    if error_type:
        return error_type, True
    if exc is not None:
        exc_error_type = getattr(exc, "error_type", None)
        if isinstance(exc_error_type, str) and exc_error_type:
            return exc_error_type, False
        return type(exc).__name__, False
    return "ExecutionError", False


def _provider_rate_limit_user_message(
    exc: BaseException | None, retry_after_seconds: int | None
) -> tuple[str, int | None]:
    # The provider's own message can carry account identifiers, so the
    # user sees fixed wording plus the provider's requested wait.
    if retry_after_seconds is None and exc is not None:
        provider_wait = provider_retry_after_seconds(exc)
        if provider_wait is not None:
            retry_after_seconds = math.ceil(provider_wait)
    message = (
        f"The model provider is rate limiting requests. Try again in about {retry_after_seconds} seconds."
        if isinstance(retry_after_seconds, int) and retry_after_seconds > 0
        else "The model provider is rate limiting requests. Try again in a moment."
    )
    return message, retry_after_seconds


def _apply_retry_aware_user_message(
    result: AgentChatErrorClassification,
    *,
    category: str,
    effective_error_type: str,
    exc: BaseException | None,
    retry_after_seconds: int | None,
) -> tuple[bool, int | None]:
    """First half of the user-message precedence; returns (matched, retry_after_seconds)."""
    if category == "internal_error":
        result["user_message"] = "We couldn't complete your request. Please try again."
    elif effective_error_type == "ToolDraftValidationUnavailableError":
        result["user_message"] = "The tool validation service is unavailable. Please try again later."
        result["retryable"] = True
    elif effective_error_type == "ArtifactPresentationContractError":
        result["user_message"] = "I couldn't display a valid artifact. Please try again."
    elif category == "generation_failed":
        result["user_message"] = GENERATED_CONTENT_FAILURE_USER_MESSAGE
    elif effective_error_type in _CONTEXT_WINDOW_ERROR_TYPES:
        result["user_message"] = _CONTEXT_WINDOW_USER_MESSAGE
    elif category == "run_budget":
        result["user_message"] = "The evaluation run has reached its spending limit."
    elif effective_error_type in {"BudgetLimitReached", "budget_limit_reached"}:
        result["user_message"] = (
            "The monthly AI budget has been reached. Contact an admin to request an increased budget."
        )
    elif effective_error_type in {"UserBudgetLimitReached", "user_budget_limit_reached"}:
        result["user_message"] = (
            "Your monthly AI budget has been reached. Contact an admin to request an increased budget."
        )
    elif effective_error_type in {"RequestLockUnavailable", "DatabaseBusyError"}:
        if retry_after_seconds is None and exc is not None:
            retry_after_seconds = getattr(exc, "retry_after_seconds", None)
        result["user_message"] = (
            DATABASE_BUSY_MESSAGE
            if effective_error_type == "DatabaseBusyError"
            else "Request coordination is temporarily unavailable. Retry shortly."
        )
    elif category == "provider_rate_limit":
        result["user_message"], retry_after_seconds = _provider_rate_limit_user_message(exc, retry_after_seconds)
    elif effective_error_type == "PlatformSecretUnavailable":
        result["user_message"] = PLATFORM_SECRET_UNAVAILABLE_MESSAGE
        if retry_after_seconds is None:
            retry_after_seconds = PLATFORM_SECRET_RETRY_AFTER_SECONDS
    elif effective_error_type == "PromptConfigReadTimeout":
        result["user_message"] = PROMPT_CONFIG_UNAVAILABLE_MESSAGE
        if retry_after_seconds is None:
            retry_after_seconds = PROMPT_CONFIG_RETRY_AFTER_SECONDS
    else:
        return False, retry_after_seconds
    return True, retry_after_seconds


def _apply_static_user_message(
    result: AgentChatErrorClassification, effective_error_type: str, effective_error_message: str
) -> None:
    """Second half of the user-message precedence, for fixed or sanitized messages."""
    if effective_error_type in _APPROVAL_USER_MESSAGES:
        result["user_message"] = _APPROVAL_USER_MESSAGES[effective_error_type]
    elif effective_error_type == "NoChatModelError":
        result["user_message"] = NO_CHAT_MODEL_MESSAGE
    elif effective_error_type in _MODEL_PRICING_USER_MESSAGES:
        result["user_message"] = _MODEL_PRICING_USER_MESSAGES[effective_error_type]
    elif effective_error_type in _CHARGE_UNKNOWN_ERROR_TYPES:
        result["user_message"] = _CHARGE_UNKNOWN_USER_MESSAGE
    elif effective_error_type == "ReasoningBudgetTooLargeError":
        result["user_message"] = REASONING_BUDGET_TOO_LARGE_MESSAGE
    elif effective_error_type == REASONING_ERROR_TYPE and (reasoning_message := _clean_string(effective_error_message)):
        result["user_message"] = reasoning_message
    elif effective_error_type == RESPONSES_API_REQUIRED_ERROR_TYPE and (
        transport_message := _clean_string(effective_error_message)
    ):
        result["user_message"] = transport_message


def classify_agent_chat_error(
    *,
    error_type: str | None = None,
    error_message: str | None = None,
    exc: BaseException | None = None,
    status_code: int | None = None,
    retryable: bool | None = None,
    retry_after_seconds: int | None = None,
    request_id: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    prefer_status_code: bool = False,
) -> AgentChatErrorClassification:
    """Return optional public classification fields for a root chat error."""

    effective_error_type, transported_error_type = _effective_error_type(error_type, exc)
    effective_error_message = error_message if error_message is not None else (str(exc) if exc is not None else "")
    effective_status_code = status_code if status_code is not None else getattr(exc, "status_code", None)
    structured_tool_error = isinstance(exc, ToolError)
    category = _category_from_provider_failure(exc) or _category_from_error(
        effective_error_type,
        effective_error_message,
        effective_status_code,
        structured_tool_error=structured_tool_error,
        transported_error_type=transported_error_type,
        prefer_status_code=prefer_status_code,
    )
    clean_provider, clean_model = _extract_provider_and_model(exc, provider, model)
    explicit_retryable = retryable
    if explicit_retryable is None and isinstance(exc, ToolError):
        explicit_retryable = exc.is_retryable

    result: AgentChatErrorClassification = {
        "error_source": _source_for_category(category),
        "error_category": category,
        "retryable": _default_retryable(category) if explicit_retryable is None else bool(explicit_retryable),
    }
    handled, retry_after_seconds = _apply_retry_aware_user_message(
        result,
        category=category,
        effective_error_type=effective_error_type,
        exc=exc,
        retry_after_seconds=retry_after_seconds,
    )
    if not handled:
        _apply_static_user_message(result, effective_error_type, effective_error_message)
    if clean_provider:
        result["provider"] = clean_provider
    if clean_model:
        result["model"] = clean_model
    clean_retry_after = _clean_retry_after(retry_after_seconds)
    if clean_retry_after is not None:
        result["retry_after_seconds"] = clean_retry_after
    if clean_request_id := _clean_string(request_id):
        result["request_id"] = clean_request_id
    return result


def classification_from_error_info(error_info: Mapping[str, Any] | None) -> Mapping[str, object]:
    """Extract already-classified fields from persisted/event error_info."""

    if not isinstance(error_info, Mapping):
        return {}
    return {key: error_info[key] for key in ERROR_CLASSIFICATION_KEYS if key in error_info}


_PERSISTED_ERROR_MESSAGES = {"DatabaseBusyError": DATABASE_BUSY_MESSAGE, "NoChatModelError": NO_CHAT_MODEL_MESSAGE}


def error_part_content(error_type: str) -> str:
    if error_type in {"BudgetLimitReached", "UserBudgetLimitReached", "RunBudgetReached"} and (
        message := classify_agent_chat_error(error_type=error_type).get("user_message")
    ):
        return f"**Error**: {message}"
    # Only persist public copy here. Exception messages can contain provider or database details.
    return f"**Error**: {_PERSISTED_ERROR_MESSAGES.get(error_type, 'Agent run failed.')}"


def error_part_extra_metadata(
    *,
    error_type: str,
    error_message: str,
    classification: Mapping[str, Any],
    structured_extras: Mapping[str, Any] | None = None,
) -> JsonObject:
    """Extra metadata for a persisted error assistant segment.

    Each diagnostic lives once at the top level (``error_type`` /
    ``error_message`` plus the classification fields); ``error_info`` is
    included only when it carries structured extras (tool identity, inputs,
    details) beyond those top-level fields. The helper owns that filtering so
    callers cannot accidentally reintroduce duplicated diagnostics.
    """

    metadata: dict[str, Any] = {
        "is_error": True,
        "error_type": error_type,
        "error_message": error_message,
    }
    metadata.update({key: classification[key] for key in ERROR_CLASSIFICATION_KEYS if key in classification})
    if structured_extras:
        filtered_extras = {
            key: structured_extras[key] for key in STRUCTURED_ERROR_INFO_KEYS if structured_extras.get(key)
        }
        if filtered_extras:
            metadata["error_info"] = filtered_extras
    return metadata


def enrich_error_info(
    error_info: Mapping[str, Any],
    *,
    exc: BaseException | None = None,
    status_code: int | None = None,
    retry_after_seconds: int | None = None,
    request_id: str | None = None,
    prefer_status_code: bool = False,
) -> JsonObject:
    """Merge classification fields into an existing error_info payload."""

    error_type = error_info.get("error_type")
    error_message = error_info.get("error_message")
    retryable = error_info.get("retryable")
    classification = classify_agent_chat_error(
        error_type=str(error_type) if error_type is not None else None,
        error_message=str(error_message) if error_message is not None else None,
        exc=exc,
        status_code=status_code,
        retryable=retryable if isinstance(retryable, bool) else None,
        retry_after_seconds=retry_after_seconds,
        request_id=request_id,
        provider=error_info.get("provider") if isinstance(error_info.get("provider"), str) else None,
        model=error_info.get("model") if isinstance(error_info.get("model"), str) else None,
        prefer_status_code=prefer_status_code,
    )
    # ``user_message`` is the classifier's actionable phrasing, not a
    # persisted classification field — fold it into ``error_message`` so the
    # surfaced message is the friendly one and the key never leaks downstream.
    # ``error_type`` deliberately stays the raw provider/exception class: it is
    # the stable machine-readable diagnostic key (joined on, filtered by, and
    # re-classified from downstream), while ``error_category``/``error_source``
    # carry the user-facing classification. Rewriting it to match the friendly
    # message would lose that diagnostic and break re-classification.
    user_message = classification.pop("user_message", None)
    merged = {**dict(error_info), **classification}
    if isinstance(user_message, str) and user_message:
        merged["error_message"] = user_message
    return merged


_MCP_CONNECTION_REQUIREMENTS = {
    "MCP_AUTH_REQUIRED": ("missing_credential", True),
    # Reauth can be retry-safe from the connect prompt or unsafe after an MCP tool's stale token.
    "MCP_REAUTH_REQUIRED": ("reauth_required", None),
}


def _public_mcp_connection_details(error_type: object, details: object) -> dict[str, str | bool] | None:
    """Expose only the current user-OAuth connection contract to SDK recovery clients."""
    if type(error_type) is not str or type(details) is not dict:
        return None
    requirement = _MCP_CONNECTION_REQUIREMENTS.get(error_type)
    if requirement is None:
        return None
    expected_reason, expected_resume_safe = requirement

    reason = details.get("reason")
    if type(reason) is not str:
        return None
    resume_safe = details.get("resume_safe")
    if (
        type(details.get("auth_type")) is not str
        or details["auth_type"] != "oauth"
        or type(details.get("credential_scope")) is not str
        or details["credential_scope"] != "user"
        or reason != expected_reason
        or type(resume_safe) is not bool
        or (expected_resume_safe is not None and resume_safe is not expected_resume_safe)
    ):
        return None

    server_id = details.get("server_id")
    server_name = details.get("server_name")
    if type(server_id) is not str or not server_id or type(server_name) is not str or not server_name:
        return None

    public: dict[str, str | bool] = {
        "auth_type": "oauth",
        "credential_scope": "user",
        "reason": reason,
        "resume_safe": resume_safe,
        "server_id": redact_text(server_id),
        "server_name": redact_text(server_name),
    }
    # Saved errors may name the server by id and name only.
    server_display_name = details.get("server_display_name")
    if type(server_display_name) is str and server_display_name:
        public["server_display_name"] = redact_text(server_display_name)
    return public


_CONNECTION_REQUIRED_STRING_FIELDS = ("provider_id", "provider_display_name", "capabilities")
_CONNECTION_REQUIRED_OPTIONAL_FIELDS = ("connection_id", "account_label")
_CONNECTION_REQUIRED_FIELDS = frozenset(
    {*_CONNECTION_REQUIRED_STRING_FIELDS, *_CONNECTION_REQUIRED_OPTIONAL_FIELDS, "owner", "reason"}
)


def _public_connection_required(error_type: object, error_info: object) -> list[dict[str, str | None]] | None:
    """The connect/reconnect prompt a ``CONNECTION_REQUIRED`` tool error carries, in its exact wire shape.

    Each entry names one provider account to connect or repair: ``provider_id``, ``provider_display_name``,
    ``owner`` (``user``), space-separated ``capabilities``, ``reason`` and the existing ``connection_id`` /
    ``account_label`` when the member has an account. A payload that deviates from that shape is not projected.
    """
    if error_type != CONNECTION_REQUIRED_ERROR_TYPE or type(error_info) is not dict:
        return None
    details = error_info.get("details")
    if type(details) is not dict:
        return None
    entries = details.get("connection_required")
    if type(entries) is not list or not entries:
        return None
    public: list[dict[str, str | None]] = []
    for entry in entries:
        if type(entry) is not dict or set(entry) != _CONNECTION_REQUIRED_FIELDS:
            return None
        if entry["owner"] != "user" or entry["reason"] not in get_args(MissingConnectionReason):
            return None
        if any(type(entry[key]) is not str or not entry[key] for key in _CONNECTION_REQUIRED_STRING_FIELDS):
            return None
        if any(entry[key] is not None and type(entry[key]) is not str for key in _CONNECTION_REQUIRED_OPTIONAL_FIELDS):
            return None
        public.append(
            {
                key: redact_text(entry[key]) if entry[key] is not None else None
                for key in sorted(_CONNECTION_REQUIRED_FIELDS)
            }
        )
    return public


def project_public_error_content(content: Mapping[str, Any], *, request_id: str | None = None) -> JsonObject:
    """Share one bounded public error envelope between live events and saved history.

    The envelope is redacted JSON: the declared diagnostic keys plus ``code``/``message``, with values the
    error's producer owns (``details`` and ``error_info`` keep their own nested shapes).
    """
    category = content.get("error_category")
    if not isinstance(category, str) or category not in AGENT_CHAT_ERROR_CATEGORIES or category == "internal_error":
        content = enrich_error_info(content, request_id=request_id)
    projected = redact_value(
        {
            key: content[key]
            for key in ("error_id", "error_type", "error_message", "tool_name", *ERROR_CLASSIFICATION_KEYS)
            if key in content
        }
    )
    error_info = content.get("error_info")
    if isinstance(error_info, Mapping) and content.get("error_source") == "tool":
        diagnostics = {
            key: error_info[key] for key in ("tool_name", "tool_display_name", "details") if key in error_info
        }
        if diagnostics:
            # Give diagnostics their own depth budget, rather than losing page rows
            # beneath the transport envelope's extra nesting.
            projected["error_info"] = redact_value(diagnostics)
    mcp_details = _public_mcp_connection_details(content.get("error_type"), content.get("details"))
    if mcp_details is not None:
        projected["details"] = mcp_details
    connection_required = _public_connection_required(content.get("error_type"), error_info)
    if connection_required is not None:
        projected["connection_required"] = connection_required
    if content.get("error_category") == "tool_failure":
        projected["error_message"] = TOOL_FAILURE_USER_MESSAGE
    projected["code"] = projected["error_category"]
    projected["message"] = projected.get("error_message") or "We couldn't complete your request. Please try again."
    return projected
