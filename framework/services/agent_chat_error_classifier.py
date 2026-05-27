"""Classify root chat errors for user-facing agent chat UI.

The chat transport already exposes stable ``error_type`` and ``error_message``
fields. This module adds a small optional contract that lets clients render
clear, user-facing error states without showing raw provider diagnostics.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from framework.security.redaction import redact_text

ERROR_CLASSIFICATION_KEYS = (
    "error_source",
    "error_category",
    "retryable",
    "provider",
    "model",
    "retry_after_seconds",
    "request_id",
)

_PROVIDER_RATE_LIMIT_TYPES = {
    "RateLimitError",
    "provider_rate_limit",
    "provider_quota_exceeded",
}
_PROVIDER_TIMEOUT_TYPES = {
    "Timeout",
    "StreamIdleTimeout",
    "provider_timeout",
}
_PROVIDER_UNAVAILABLE_TYPES = {
    "APIConnectionError",
    "ServiceUnavailableError",
    "InternalServerError",
    "provider_unavailable",
}
_PROVIDER_AUTH_TYPES = {
    "AuthenticationError",
    "PermissionDeniedError",
    "provider_auth",
    "provider_api_key",
}
_PROVIDER_REQUEST_TYPES = {
    "BadRequestError",
    "ContextWindowExceededError",
    "provider_rejected_request",
}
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
        "tool_failure",
        "persistence_failure",
        "network",
        "stream_parse",
        "internal_error",
    }


def _category_from_status(status_code: int | None) -> str | None:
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


def _category_from_error(
    error_type: str,
    error_message: str,
    status_code: int | None,
    *,
    prefer_status_code: bool = False,
) -> str:
    normalized_message = _message_key(error_message)

    if prefer_status_code and (status_category := _category_from_status(status_code)):
        return status_category

    if error_type in {"TenantBudgetExceeded", "tenant_budget_exceeded"}:
        return "tenant_budget"
    if error_type in {"UserBudgetExceeded", "user_budget_exceeded"}:
        return "user_budget"
    if error_type in {"LLMRateLimitExceeded", "llm_rate_limit_exceeded"}:
        return "agent_rate_limit"
    if error_type in {"TenantModelPolicyError", "tenant_model_policy_violation", "ModelPricingMissingError"}:
        return "model_policy"
    if error_type == "HistoryBudgetExceeded":
        return "request_too_large"
    if error_type in {"OperationCancelled", "CancelledError"}:
        return "request_cancelled"

    if error_type in _PROVIDER_RATE_LIMIT_TYPES:
        return "provider_rate_limit"
    if error_type in _PROVIDER_TIMEOUT_TYPES:
        return "provider_timeout"
    if error_type in _PROVIDER_UNAVAILABLE_TYPES:
        return "provider_unavailable"
    if error_type in _PROVIDER_AUTH_TYPES:
        return "provider_auth"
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

    if error_type in {"ToolNotFound", "ToolNotFoundError"} or "tool_not_found" in normalized_message:
        return "tool_unavailable"
    if error_type in {"ToolError", "ToolExecutionError"} or "tool_failed" in normalized_message:
        return "tool_failure"
    if error_type in {"PersistenceError", "PersistenceFailure"} or "could_not_save" in normalized_message:
        return "persistence_failure"

    return _category_from_status(status_code) or "internal_error"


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
) -> dict[str, Any]:
    """Return optional public classification fields for a root chat error."""

    effective_error_type = error_type or (type(exc).__name__ if exc is not None else "ExecutionError")
    effective_error_message = error_message if error_message is not None else (str(exc) if exc is not None else "")
    category = _category_from_error(
        effective_error_type,
        effective_error_message,
        status_code,
        prefer_status_code=prefer_status_code,
    )
    clean_provider, clean_model = _extract_provider_and_model(exc, provider, model)

    result: dict[str, Any] = {
        "error_source": _source_for_category(category),
        "error_category": category,
        "retryable": _default_retryable(category) if retryable is None else bool(retryable),
    }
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


def classification_from_error_info(error_info: Mapping[str, Any] | None) -> dict[str, Any]:
    """Extract already-classified fields from persisted/event error_info."""

    if not isinstance(error_info, Mapping):
        return {}
    return {key: error_info[key] for key in ERROR_CLASSIFICATION_KEYS if key in error_info}


def enrich_error_info(
    error_info: Mapping[str, Any],
    *,
    exc: BaseException | None = None,
    status_code: int | None = None,
    retry_after_seconds: int | None = None,
    request_id: str | None = None,
    prefer_status_code: bool = False,
) -> dict[str, Any]:
    """Merge classification fields into an existing error_info payload."""

    error_type = error_info.get("error_type")
    error_message = error_info.get("error_message")
    classification = classify_agent_chat_error(
        error_type=str(error_type) if error_type is not None else None,
        error_message=str(error_message) if error_message is not None else None,
        exc=exc,
        status_code=status_code,
        retry_after_seconds=retry_after_seconds,
        request_id=request_id,
        provider=error_info.get("provider") if isinstance(error_info.get("provider"), str) else None,
        model=error_info.get("model") if isinstance(error_info.get("model"), str) else None,
        prefer_status_code=prefer_status_code,
    )
    return {**dict(error_info), **classification_from_error_info(error_info), **classification}
