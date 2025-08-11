from __future__ import annotations
import json
from typing import Any, Optional, Dict, Union, List
from enum import Enum
from pydantic import BaseModel, Field
from typing import TYPE_CHECKING

# Avoid importing framework modules at import time to prevent circular imports.
# Only import ErrorInfo for type checking; import at runtime inside methods.
if TYPE_CHECKING:  # pragma: no cover
    from framework.models.core_models import ErrorInfo

# --- Error Recovery Strategies ---

class ErrorRecoveryStrategy(Enum):
    """Different strategies for error recovery."""
    RETRY_WITH_SAME_PARAMS = "retry_same"
    RETRY_WITH_DIFFERENT_PARAMS = "retry_different"
    USE_DIFFERENT_TOOL = "use_different_tool"
    REQUEST_USER_INPUT = "request_user_input"
    ABORT_TASK = "abort_task"

# --- Standard Exception Classes ---

class FrameworkError(Exception):
    """Base class for framework-specific exceptions."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_error_info(self) -> 'ErrorInfo':
        """Convert exception to ErrorInfo model."""
        from framework.models.core_models import ErrorInfo  # Local import to avoid circular import
        return ErrorInfo(
            message=self.message,
            type=self.__class__.__name__,
            details=self.details,
            retryable=False,
            tool_name=None,
            inputs=None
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
        recovery_strategy: Optional[ErrorRecoveryStrategy] = None,
        recovery_suggestions: Optional[List[str]] = None,
        similar_tools: Optional[List[str]] = None,
        execution_id: Optional[str] = None,
    ):
        super().__init__(message, details)
        self.tool_name = tool_name
        self.error_type = error_type
        self.inputs = inputs or {}
        self._is_retryable = is_retryable
        self.documentation_content = documentation_content
        self.recovery_strategy = recovery_strategy
        self.recovery_suggestions = recovery_suggestions or []
        self.similar_tools = similar_tools or []
        self.execution_id = execution_id

    @property
    def is_retryable(self) -> Optional[bool]:
        """Provides access to the retryable hint."""
        return getattr(self, "_is_retryable", None)

    def __str__(self):
        return f"{type(self).__name__}(Tool: {self.tool_name}): {self.message}"

    def to_error_info(self) -> 'ErrorInfo':
        """Convert exception to ErrorInfo model."""
        from framework.models.core_models import ErrorInfo  # Local import to avoid circular import
        return ErrorInfo(
            message=self.message,
            type=self.__class__.__name__,
            details=self.details,
            retryable=self.is_retryable or False,
            tool_name=self.tool_name,
            inputs=self.inputs
        )
    
    def to_llm_message(self) -> str:
        """
        Convert error to LLM-friendly message with recovery guidance.
        
        This creates a structured message that helps LLMs understand what went wrong
        and how to recover from the error.
        """
        error_type = type(self).__name__
        
        # Create structured error message
        message_parts = [
            f"🚨 Tool Error: {self.tool_name or 'Unknown'}",
            f"Error Type: {error_type}",
            f"Error Message: {self.message}",
            ""
        ]
        
        # Add context if available
        if self.execution_id or self.inputs:
            message_parts.append("📋 Context:")
            if self.execution_id:
                message_parts.append(f"  - Execution ID: {self.execution_id}")
            if self.inputs:
                message_parts.append(f"  - Inputs provided: {list(self.inputs.keys())}")
                message_parts.append(f"  - Input values: {json.dumps(self.inputs, indent=2, default=str)}")
            message_parts.append("")
        
        # Add expected format if available (for validation errors)
        if self.details and 'expected_format' in self.details:
            message_parts.extend([
                "📝 Expected Format:",
                json.dumps(self.details['expected_format'], indent=2),
                ""
            ])
        
        # Add recovery suggestions
        if self.recovery_suggestions:
            message_parts.extend([
                "💡 Recovery Suggestions:",
                *[f"  • {suggestion}" for suggestion in self.recovery_suggestions],
                ""
            ])
        
        # Add similar tools if available
        if self.similar_tools:
            message_parts.extend([
                "🔧 Alternative Tools:",
                *[f"  • {tool}" for tool in self.similar_tools],
                ""
            ])
        
        # Add recovery strategy guidance
        if self.recovery_strategy:
            strategy_guidance = self._get_strategy_guidance()
            if strategy_guidance:
                message_parts.extend([
                    "🎯 Recommended Action:",
                    f"  {strategy_guidance}",
                    ""
                ])
        
        return "\n".join(message_parts)
    
    def _get_strategy_guidance(self) -> str:
        """Get guidance based on recovery strategy."""
        if not self.recovery_strategy:
            return ""
            
        if self.recovery_strategy == ErrorRecoveryStrategy.RETRY_WITH_SAME_PARAMS:
            return "Try calling the same tool again with identical parameters (transient error)"
        elif self.recovery_strategy == ErrorRecoveryStrategy.RETRY_WITH_DIFFERENT_PARAMS:
            return "Modify the parameters based on the error message and try again"
        elif self.recovery_strategy == ErrorRecoveryStrategy.USE_DIFFERENT_TOOL:
            return "Consider using one of the alternative tools listed above"
        elif self.recovery_strategy == ErrorRecoveryStrategy.REQUEST_USER_INPUT:
            return "Ask the user for clarification or additional information"
        elif self.recovery_strategy == ErrorRecoveryStrategy.ABORT_TASK:
            return "This error cannot be recovered from - inform the user of the failure"
        else:
            return "Analyze the error and determine the best course of action"


class ToolValidationError(ToolError):
    """Error during tool argument parsing or validation."""

    def __init__(
        self,
        message: str,
        tool_name: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        documentation_content: Optional[str] = None,
        recovery_suggestions: Optional[List[str]] = None,
        similar_tools: Optional[List[str]] = None,
        execution_id: Optional[str] = None,
    ):
        # Validation errors are typically not retryable with the same input
        super().__init__(
            message=message, 
            tool_name=tool_name, 
            details=details, 
            is_retryable=False,
            documentation_content=documentation_content,
            recovery_strategy=ErrorRecoveryStrategy.RETRY_WITH_DIFFERENT_PARAMS,
            recovery_suggestions=recovery_suggestions,
            similar_tools=similar_tools,
            execution_id=execution_id,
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
        recovery_suggestions: Optional[List[str]] = None,
        similar_tools: Optional[List[str]] = None,
    ):
        # Determine recovery strategy based on retryability
        recovery_strategy = (
            ErrorRecoveryStrategy.RETRY_WITH_SAME_PARAMS if is_retryable 
            else ErrorRecoveryStrategy.USE_DIFFERENT_TOOL
        )
        
        super().__init__(
            message=message,
            tool_name=tool_name,
            details=details,
            is_retryable=is_retryable,
            error_type=error_type,
            inputs=inputs,
            documentation_content=documentation_content,
            recovery_strategy=recovery_strategy,
            recovery_suggestions=recovery_suggestions,
            similar_tools=similar_tools,
            execution_id=execution_id,
        )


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
        recovery_suggestions: Optional[List[str]] = None,
        similar_tools: Optional[List[str]] = None,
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
            recovery_suggestions=recovery_suggestions,
            similar_tools=similar_tools,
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
        similar_tools: Optional[List[str]] = None,
        execution_id: Optional[str] = None,
    ):
        super().__init__(
            message=message, 
            tool_name=tool_name, 
            details=details, 
            is_retryable=False,
            documentation_content=documentation_content,
            recovery_strategy=ErrorRecoveryStrategy.USE_DIFFERENT_TOOL,
            similar_tools=similar_tools,
            execution_id=execution_id,
        )


class ToolErrorData(BaseModel):
    """Pydantic model for structured data representation of a tool error in responses/chunks."""

    tool_name: Optional[str] = Field(None, description="Name of the tool that failed")
    # Use specific strings for error types, matching exception class names where possible
    error_type: str = Field(
        description="Type of error (e.g., 'ToolValidationError', 'ToolExecutionError', 'ToolNotFoundError', 'JSONDecodeError', 'TypeError')"
    )
    message: str = Field(description="Detailed error message")


# --- Error Recovery Manager ---

class ErrorRecoveryManager:
    """
    Manages error recovery strategies and context creation.
    
    This provides the main interface for creating rich error contexts
    that help LLMs recover from errors.
    """
    
    def __init__(self, available_tools: Optional[List[str]] = None):
        self.available_tools = available_tools or []
    
    def enhance_error(
        self,
        error: Exception,
        tool_name: str,
        inputs: Dict[str, Any],
        execution_id: str,
        available_tools: Optional[List[str]] = None
    ) -> Exception:
        """
        Enhance an error with recovery context.
        
        Args:
            error: The exception that occurred
            tool_name: Name of the tool that failed
            inputs: Inputs provided to the tool
            execution_id: Unique execution identifier
            available_tools: List of available tools
            
        Returns:
            Enhanced exception with recovery context
        """
        available_tools = available_tools or self.available_tools
        
        # If it's already a ToolError, enhance it
        if isinstance(error, ToolError):
            enhanced_error = error
        else:
            # Convert to appropriate ToolError type
            if "validation" in str(error).lower() or "parameter" in str(error).lower():
                enhanced_error = ToolValidationError(
                    message=str(error),
                    tool_name=tool_name,
                    execution_id=execution_id,
                )
                enhanced_error.inputs = inputs  # Set inputs directly on the instance
            else:
                enhanced_error = ToolExecutionError(
                    message=str(error),
                    tool_name=tool_name,
                    inputs=inputs,
                    execution_id=execution_id,
                    is_retryable=self._is_retryable_error(error)
                )
            enhanced_error.__cause__ = error
        
        # Add recovery suggestions and similar tools
        enhanced_error.recovery_suggestions = self._generate_recovery_suggestions(enhanced_error, tool_name, inputs)
        enhanced_error.similar_tools = self._find_similar_tools(tool_name, available_tools)
        
        # Set expected format for validation errors
        if isinstance(enhanced_error, ToolValidationError):
            enhanced_error.details = enhanced_error.details or {}
            expected_format = self._get_expected_format(enhanced_error)
            if expected_format:
                enhanced_error.details['expected_format'] = expected_format
        
        return enhanced_error
    
    def _is_retryable_error(self, error: Exception) -> bool:
        """Determine if an error is retryable."""
        error_str = str(error).lower()
        return (
            "network" in error_str or
            "timeout" in error_str or
            "connection" in error_str or
            "rate limit" in error_str
        )
    
    def _generate_recovery_suggestions(
        self,
        error: Exception,
        tool_name: str,
        inputs: Dict[str, Any]
    ) -> List[str]:
        """Generate specific recovery suggestions based on the error."""
        suggestions = []
        
        if isinstance(error, ToolValidationError):
            # Extract specific validation errors
            if hasattr(error, 'details') and error.details:
                validation_errors = error.details.get('validation_errors', [])
                for val_error in validation_errors:
                    field = val_error.get('field')
                    error_type = val_error.get('error_type')
                    
                    if error_type == 'missing':
                        suggestions.append(f"Add the required parameter '{field}'")
                    elif error_type == 'extra_forbidden':
                        suggestions.append(f"Remove the unexpected parameter '{field}'")
                    elif error_type == 'type_error':
                        suggestions.append(f"Fix the type of parameter '{field}' - {val_error.get('message', '')}")
                    else:
                        suggestions.append(f"Fix parameter '{field}': {val_error.get('message', '')}")
            else:
                suggestions.append("Check parameter names and types against the tool schema")
        
        elif isinstance(error, ToolExecutionError):
            error_str = str(error).lower()
            if "permission" in error_str:
                suggestions.append("Check if you have the necessary permissions for this operation")
            elif "file not found" in error_str:
                suggestions.append("Verify the file path exists and is accessible")
            elif "connection" in error_str:
                suggestions.append("Check network connectivity and try again")
            else:
                suggestions.append("Review the error message and adjust your approach")
        
        else:
            suggestions.append("Review the error details and modify your approach")
        
        # Add general suggestions
        suggestions.append(f"Consult the {tool_name} tool documentation for usage examples")
        
        return suggestions
    
    def _find_similar_tools(self, tool_name: str, available_tools: List[str]) -> List[str]:
        """Find tools with similar names or functionality."""
        similar = []
        
        # Simple similarity based on name overlap
        tool_words = tool_name.lower().split('_')
        
        for available_tool in available_tools:
            if available_tool == tool_name:
                continue
                
            available_words = available_tool.lower().split('_')
            
            # Check for word overlap
            overlap = set(tool_words) & set(available_words)
            if overlap:
                similar.append(available_tool)
        
        return similar[:5]  # Limit to top 5 similar tools
    
    def _get_expected_format(self, error: Exception) -> Optional[Dict[str, Any]]:
        """Extract expected format from validation errors."""
        if isinstance(error, ToolValidationError):
            if hasattr(error, 'details') and error.details:
                required_fields = error.details.get('required_fields', [])
                optional_fields = error.details.get('optional_fields', [])
                
                if required_fields or optional_fields:
                    format_dict = {}
                    
                    for field in required_fields:
                        format_dict[field] = "<required>"
                    
                    for field in optional_fields:
                        format_dict[field] = "<optional>"
                    
                    return format_dict
        
        return None


# --- Convenience Functions ---

def create_llm_friendly_error_message(
    error: Exception,
    tool_name: str,
    inputs: Dict[str, Any],
    execution_id: str,
    available_tools: Optional[List[str]] = None
) -> str:
    """
    Create an LLM-friendly error message for recovery.
    
    Args:
        error: The exception that occurred
        tool_name: Name of the tool that failed
        inputs: Inputs provided to the tool
        execution_id: Unique execution identifier
        available_tools: List of available tools
        
    Returns:
        LLM-friendly error message
    """
    recovery_manager = ErrorRecoveryManager(available_tools)
    enhanced_error = recovery_manager.enhance_error(
        error=error,
        tool_name=tool_name,
        inputs=inputs,
        execution_id=execution_id,
        available_tools=available_tools
    )
    
    if hasattr(enhanced_error, 'to_llm_message') and callable(getattr(enhanced_error, 'to_llm_message', None)):
        return enhanced_error.to_llm_message()  # type: ignore
    else:
        return str(enhanced_error)


def enhance_tool_error_for_llm(
    error: Exception,
    tool_name: str,
    inputs: Dict[str, Any],
    execution_id: str,
    available_tools: Optional[List[str]] = None
) -> Exception:
    """
    Enhance a tool error with LLM-friendly context.
    
    Args:
        error: Original exception
        tool_name: Name of the tool that failed
        inputs: Inputs provided to the tool
        execution_id: Unique execution identifier
        available_tools: List of available tools
        
    Returns:
        Enhanced exception with LLM context
    """
    recovery_manager = ErrorRecoveryManager(available_tools)
    return recovery_manager.enhance_error(
        error=error,
        tool_name=tool_name,
        inputs=inputs,
        execution_id=execution_id,
        available_tools=available_tools
    )