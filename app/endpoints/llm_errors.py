"""User-facing error details for the LLM endpoints."""

from typing import Any

from framework.llm.provider_model_access import ProviderCredentialValidationError
from framework.services.agent_chat_error_classifier import classify_agent_chat_error


def _classified_llm_http_detail(
    error: BaseException,
    default_message: str,
    *,
    model: str | None = None,
) -> dict[str, Any]:
    classification = classify_agent_chat_error(
        error_type=type(error).__name__,
        error_message=str(error),
        exc=error,
        model=model,
    )
    user_message = classification.pop("user_message", None)
    return {
        "message": user_message if isinstance(user_message, str) and user_message else default_message,
        "error_type": type(error).__name__,
        **classification,
    }


def sanitize_provider_error(error: Exception) -> str:
    if isinstance(error, ProviderCredentialValidationError):
        if error.code == "model_not_accessible" and error.model_id:
            return f"This API key does not include access to {error.model_id}."
        if error.code == "credential_rejected":
            return "The provider rejected this API key."
        if error.code == "provider_timeout":
            return "The provider key test timed out."
    provider_error = str(error).strip()
    if not provider_error:
        return "API key validation failed"
    lowered = provider_error.lower()
    if "invalid" in lowered or "unauthorized" in lowered or "authentication" in lowered:
        return "The provider rejected this API key."
    if "timeout" in lowered or "timed out" in lowered:
        return "The provider key test timed out."
    return "API key validation failed."
