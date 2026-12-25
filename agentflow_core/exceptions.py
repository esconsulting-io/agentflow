"""
Framework exception classes.

This module provides standardized exception handling for the framework,
including tool errors and validation errors.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from agentflow_core.security.redaction import redact_text, redact_value

# --- Helpers ---

# Max characters per value when truncating inputs/details for error context
_TRUNCATE_LIMIT = 500


def _truncate_for_error_context(data: dict[str, Any] | None, limit: int = _TRUNCATE_LIMIT) -> dict[str, Any] | None:
    """Bound individual diagnostics without flattening structured recovery details."""
    return redact_value(data, max_string=limit)


class ErrorInfo(BaseModel):
    """Standardized error information for all error types."""

    error_message: str = Field(description="Detailed error message")
    error_type: str = Field(description="Type of error (e.g., 'ToolValidationError', 'ToolExecutionError')")
    details: Any | None = Field(None, description="Additional context/details about the error")
    retryable: bool = Field(False, description="Whether the error can be retried")
    tool_name: str | None = Field(None, description="Name of the tool that failed (if applicable)")
    inputs: dict[str, Any] | None = Field(None, description="Inputs that caused the error (if applicable)")


# --- Standard Exception Classes ---


class FrameworkError(Exception):
    """Base class for framework-specific exceptions."""

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_error_info(self) -> ErrorInfo:
        """Convert exception to ErrorInfo model."""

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


class ExtensionContributionError(ValueError):
    """Raised when an extension declares an invalid contribution."""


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
