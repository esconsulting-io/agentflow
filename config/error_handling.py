from __future__ import annotations
from typing import Any, Optional, Dict, Union
from pydantic import BaseModel, Field

from framework.models.core_models import ErrorInfo

# --- Standard Exception Classes ---

class FrameworkError(Exception):
    """Base class for framework-specific exceptions."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_error_info(self) -> ErrorInfo:
        """Convert exception to ErrorInfo model."""
        return ErrorInfo(
            message=self.message,
            type=self.__class__.__name__,
            details=self.details
        )


class ToolError(FrameworkError):
    """Base class for errors related to tool definition or execution."""

    def __init__(
        self,
        message: str,
        tool_name: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        is_retryable: Optional[bool] = None,
        error_type: Optional[str] = None,
        inputs: Optional[Dict[str, Any]] = None,
        documentation_content: Optional[str] = None,
    ):
        super().__init__(message, details)
        self.tool_name = tool_name
        self.error_type = error_type
        self.inputs = inputs
        self._is_retryable = is_retryable
        self.documentation_content = documentation_content

    @property
    def is_retryable(self) -> Optional[bool]:
        """Provides access to the retryable hint."""
        return getattr(self, "_is_retryable", None)

    def __str__(self):
        return f"{type(self).__name__}(Tool: {self.tool_name}): {self.message}"

    def to_error_info(self) -> ErrorInfo:
        """Convert exception to ErrorInfo model."""
        return ErrorInfo(
            message=self.message,
            type=self.__class__.__name__,
            details=self.details,
            tool_name=self.tool_name
        )


class ToolValidationError(ToolError):
    """Error during tool argument parsing or validation."""

    def __init__(
        self,
        message: str,
        tool_name: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        documentation_content: Optional[str] = None,
    ):
        # Validation errors are typically not retryable with the same input
        super().__init__(
            message=message, 
            tool_name=tool_name, 
            details=details, 
            is_retryable=False,
            documentation_content=documentation_content,
        )


class ToolExecutionError(ToolError):
    """Error during the actual execution of the tool's function."""

    def __init__(
        self,
        message: str,
        tool_name: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        is_retryable: Optional[bool] = None,
        execution_id: Optional[str] = None,
        error_type: Optional[str] = None,
        inputs: Optional[Dict[str, Any]] = None,
        documentation_content: Optional[str] = None,
    ):
        super().__init__(
            message=message,
            tool_name=tool_name,
            details=details,
            is_retryable=is_retryable,
            error_type=error_type,
            inputs=inputs,
            documentation_content=documentation_content,
        )
        self.execution_id = execution_id


class ToolRetryFailedError(ToolExecutionError):
    """Error indicating all retry attempts for a tool have failed."""

    def __init__(
        self,
        message: str,
        tool_name: Optional[str] = None,
        attempts: int = 0,
        last_exception: Optional[Exception] = None,
        details: Optional[Dict[str, Any]] = None,
        execution_id: Optional[str] = None,
        error_type: Optional[str] = None,
        inputs: Optional[Dict[str, Any]] = None,
        documentation_content: Optional[str] = None,
    ):
        final_message = f"Tool '{tool_name}' failed after {attempts} attempt(s). Last error: {last_exception}. Original Message: {message}"
        base_details = {"attempts": attempts, "last_exception": str(last_exception)}
        if details:
            base_details.update(details)
        
        final_inputs = inputs
        if final_inputs is None and hasattr(last_exception, 'inputs'):
            final_inputs = getattr(last_exception, 'inputs', None)
            
        final_error_type = error_type
        if final_error_type is None and hasattr(last_exception, 'error_type'):
            final_error_type = getattr(last_exception, 'error_type', None)

        # Inherit documentation_content from last_exception if not provided
        final_documentation_content = documentation_content
        if final_documentation_content is None and hasattr(last_exception, 'documentation_content'):
            final_documentation_content = getattr(last_exception, 'documentation_content', None)

        super().__init__(
            message=final_message,
            tool_name=tool_name,
            details=base_details,
            is_retryable=False,
            execution_id=execution_id,
            error_type=final_error_type,
            inputs=final_inputs,
            documentation_content=final_documentation_content,
        )
        self.attempts = attempts
        self.last_exception = last_exception


class ToolNotFoundError(ToolError):
    """Error when a requested tool is not registered."""

    def __init__(
        self,
        message: str,
        tool_name: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        documentation_content: Optional[str] = None,
    ):
        super().__init__(
            message=message, 
            tool_name=tool_name, 
            details=details, 
            is_retryable=False,
            documentation_content=documentation_content,
        )


class ToolErrorData(BaseModel):
    """Pydantic model for structured data representation of a tool error in responses/chunks."""

    tool_name: Optional[str] = Field(None, description="Name of the tool that failed")
    # Use specific strings for error types, matching exception class names where possible
    error_type: str = Field(
        description="Type of error (e.g., 'ToolValidationError', 'ToolExecutionError', 'ToolNotFoundError', 'JSONDecodeError', 'TypeError')"
    )
    message: str = Field(description="Detailed error message")