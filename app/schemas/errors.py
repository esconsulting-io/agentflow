"""Shared API error schemas."""

from typing import Any

from pydantic import BaseModel, Field


class ApiErrorEnvelope(BaseModel):
    """Structured envelope for ``HTTPException`` responses when ``AGENTFLOW_STRUCTURED_ERRORS`` is on."""

    code: str = Field(..., description="Stable machine-readable error code.")
    message: str = Field(..., description="Human-readable error summary.")
    request_id: str = Field(..., description="Request correlation ID, also returned in X-Request-ID.")
    details: dict[str, Any] | list[Any] | None = Field(None, description="Optional structured error details.")
    retry_after_seconds: int | None = Field(None, description="Retry delay for retryable throttling errors.")
