"""User-facing error details for the LLM endpoints."""

from typing import Any

from agentflow_core.agent_chat_error_classifier import classify_agent_chat_error
from agentflow_core.llm.provider_model_access import ProviderCredentialValidationError
from agentflow_core.llm.providers.bedrock_access import BedrockModelDiscoveryError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger()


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


def bedrock_discovery_copy(exc: BedrockModelDiscoveryError) -> str:
    """Authored detail for a discovery failure (502 upstream, 504 timeout); the provider-facing cause is only logged."""
    logger.warning(
        "Bedrock model discovery failed",
        event="llm.bedrock_discovery_failed",
        data={"status_code": exc.status_code, "error": redact_text(str(exc), max_chars=500)},
    )
    if exc.status_code == 504:
        return "Bedrock model discovery timed out before the model list was read. Try again."
    return "Bedrock model discovery failed. Check the AWS region, credentials and model access, then try again."
