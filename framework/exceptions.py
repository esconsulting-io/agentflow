"""
Framework exception classes.

This module provides standardized exception handling for the framework,
including tool errors and validation errors.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from framework.security.redaction import redact_text

# Avoid importing framework modules at import time to prevent circular imports.
# Only import ErrorInfo for type checking; import at runtime inside methods.
if TYPE_CHECKING:  # pragma: no cover
    from framework.models.core_models import ErrorInfo


# --- Helpers ---

# Max characters per value when truncating inputs/details for error context
_TRUNCATE_LIMIT = 500


def _truncate_for_error_context(data: dict[str, Any] | None, limit: int = _TRUNCATE_LIMIT) -> dict[str, Any] | None:
    """Truncate large values in a dict to prevent context blowup in error messages.

    Callers in ``framework/tools/tool.py`` already pre-redact ``details`` /
    ``inputs`` via ``redact_value(args)`` before constructing the
    ``ToolValidationError`` / ``ToolExecutionError`` — so secret-bearing
    keys are already replaced with ``[REDACTED]`` by the time we land
    here. This function's job is therefore to bound the size for the
    error envelope (default 500 chars per value), not to re-run secret
    redaction. Skipping the second ``redact_value`` pass also avoids the
    nested-truncation-marker noise bugbot flagged when the inner pass's
    ``max_string=4096`` and the outer's ``max_string=500`` disagreed on
    the cutoff.
    """
    if not data:
        return data
    truncated = {}
    for key, value in data.items():
        if isinstance(value, str):
            # ``redact_text`` is idempotent: its SENSITIVE_VALUE_PATTERNS
            # pass has no effect on strings already redacted at the call
            # site, and it gives us the truncation we want at this layer.
            truncated[key] = redact_text(value, max_chars=limit)
        elif isinstance(value, (list, dict)):
            serialized = str(value)
            if len(serialized) > limit:
                truncated[key] = serialized[:limit] + f"... [truncated, {len(serialized)} chars total]"
            else:
                truncated[key] = value
        else:
            truncated[key] = value
    return truncated


# --- Standard Exception Classes ---


class FrameworkError(Exception):
    """Base class for framework-specific exceptions."""

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_error_info(self) -> ErrorInfo:
        """Convert exception to ErrorInfo model."""
        from framework.models.core_models import ErrorInfo

        return ErrorInfo(
            error_message=self.message,
            error_type=self.__class__.__name__,
            details=_truncate_for_error_context(self.details),
            retryable=False,
            tool_name=None,
            inputs=None,
        )


class MalformedSchemaError(FrameworkError):
    """Tool argument schema is structurally broken (unresolved $ref, etc.).

    Distinct from ``ValueError``/``TypeError``/``RuntimeError`` so the outer
    permissive catches in schema-cleanup paths do not silently downgrade a
    malformed schema to an empty ``{"type":"object","properties":{}}`` shape.
    """


class OptimisticLockError(ValueError):
    """Artifact content write lost the version race against a concurrent update.

    Subclasses ``ValueError`` so HTTP callers can translate it to a 409 by catching a
    dedicated type instead of prefix-matching the exception message string.
    """


class ArtifactActionEventLimitError(ValueError):
    """A new artifact action event would exceed its persisted event limit."""


class ToolError(FrameworkError):
    """Base class for errors related to tool definition or execution."""

    def __init__(
        self,
        message: str,
        tool_name: str | None = None,
        details: dict[str, Any] | None = None,
        is_retryable: bool | None = None,
        error_type: str | None = None,
        inputs: dict[str, Any] | None = None,
        execution_id: str | None = None,
    ):
        super().__init__(message, details)
        self.tool_name = tool_name
        # Keep a stable machine-readable type even when callers omit one.
        self.error_type = error_type or self.__class__.__name__
        self.inputs = inputs or {}
        self._is_retryable = is_retryable
        self.execution_id = execution_id

    @property
    def is_retryable(self) -> bool | None:
        """Provides access to the retryable hint."""
        return getattr(self, "_is_retryable", None)

    def __str__(self):
        return f"{type(self).__name__}(Tool: {self.tool_name}): {redact_text(self.message)}"

    def to_error_info(self) -> ErrorInfo:
        """Convert exception to ErrorInfo model."""
        from framework.models.core_models import ErrorInfo

        return ErrorInfo(
            error_message=redact_text(self.message),
            error_type=self.error_type,
            details=_truncate_for_error_context(self.details),
            retryable=self.is_retryable or False,
            tool_name=self.tool_name,
            inputs=_truncate_for_error_context(self.inputs),
        )


class ToolValidationError(ToolError):
    """Error during tool argument parsing or validation."""

    def __init__(
        self,
        message: str,
        tool_name: str | None = None,
        details: dict[str, Any] | None = None,
        execution_id: str | None = None,
    ):
        super().__init__(
            message=message,
            tool_name=tool_name,
            details=details,
            is_retryable=False,
            execution_id=execution_id,
        )


class ToolExecutionError(ToolError):
    """Error during the actual execution of the tool's function."""

    def __init__(
        self,
        message: str,
        tool_name: str | None = None,
        details: dict[str, Any] | None = None,
        is_retryable: bool | None = None,
        execution_id: str | None = None,
        error_type: str | None = None,
        inputs: dict[str, Any] | None = None,
    ):
        super().__init__(
            message=message,
            tool_name=tool_name,
            details=details,
            is_retryable=is_retryable,
            error_type=error_type,
            inputs=inputs,
            execution_id=execution_id,
        )


class ToolRetryFailedError(ToolExecutionError):
    """Error indicating all retry attempts for a tool have failed."""

    def __init__(
        self,
        message: str,
        tool_name: str | None = None,
        attempts: int = 0,
        last_exception: Exception | None = None,
        details: dict[str, Any] | None = None,
        execution_id: str | None = None,
        error_type: str | None = None,
        inputs: dict[str, Any] | None = None,
    ):
        final_message = (
            f"Tool '{tool_name}' failed after {attempts} attempt(s). "
            f"Last error: {last_exception}. Original Message: {message}"
        )
        base_details = {"attempts": attempts, "last_exception": str(last_exception)}
        if details:
            base_details.update(details)

        final_inputs = inputs
        if final_inputs is None and hasattr(last_exception, "inputs"):
            final_inputs = getattr(last_exception, "inputs", None)

        final_error_type = error_type
        if final_error_type is None and hasattr(last_exception, "error_type"):
            final_error_type = getattr(last_exception, "error_type", None)

        super().__init__(
            message=final_message,
            tool_name=tool_name,
            details=base_details,
            is_retryable=False,
            execution_id=execution_id,
            error_type=final_error_type,
            inputs=final_inputs,
        )
        self.attempts = attempts
        self.last_exception = last_exception


class ToolNotFoundError(ToolError):
    """Error when a requested tool is not registered."""

    def __init__(
        self,
        message: str,
        tool_name: str | None = None,
        details: dict[str, Any] | None = None,
        execution_id: str | None = None,
    ):
        super().__init__(
            message=message,
            tool_name=tool_name,
            details=details,
            is_retryable=False,
            execution_id=execution_id,
        )


class ToolErrorData(BaseModel):
    """Pydantic model for structured data representation of a tool error in responses/chunks."""

    tool_name: str | None = Field(None, description="Name of the tool that failed")
    error_type: str = Field(
        description="Type of error (e.g., 'ToolValidationError', 'ToolExecutionError', 'ToolNotFoundError')"
    )
    message: str = Field(description="Detailed error message")
    retryable: bool | None = Field(None, description="Whether the error may be retried")
    details: dict[str, Any] | None = Field(None, description="Additional context payload")
    inputs: dict[str, Any] | None = Field(None, description="Inputs associated with failure")
    execution_id: str | None = Field(None, description="Execution identifier for tracing")
