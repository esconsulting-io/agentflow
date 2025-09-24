"""
Core Models

Internal models used throughout the framework for tool/agent execution.
These are NOT exposed via the API - see api_models.py for API contracts.
"""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .enums import ExecutionType, MessageRole, RetryStrategy


# === CORE MESSAGE MODELS ===
class BaseAgentInfo(BaseModel):
    """Base model for agent information."""

    name: str
    description: str | None = None
    icon: str | None = None
    tool_count: int = 0
    sub_agent_count: int = 0


class ToolInfoResponse(BaseModel):
    """Response model for tool information."""

    name: str
    description: str
    agent_name: str
    parameters: dict = {}
    examples: list = []


class HistoryMessage(BaseModel):
    """Enhanced history message with support for nested agent and tool calls."""

    role: MessageRole
    content: str
    message_id: str = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}")
    tool_results: list["ToolResponse"] | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    parent_call_id: str | None = None  # Track parent call for nesting
    call_depth: int | None = 0  # Track nesting depth
    timestamp: datetime | None = Field(default_factory=datetime.now)
    conversation_id: str | None = None  # Track conversation across the system
    error: dict[str, Any] | None = None


# === REQUEST/RESPONSE MODELS ===


class ToolRequest(BaseModel):
    """Request to a tool."""

    name: str
    arguments: dict[str, Any]
    call_id: str = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:8]}")
    parent_call_id: str | None = None
    call_depth: int | None = 0
    timestamp: datetime | None = Field(default_factory=datetime.now)
    conversation_id: str | None = None


class ErrorInfo(BaseModel):
    """Standardized error information for all error types."""

    message: str = Field(description="Detailed error message")
    type: str = Field(
        description="Type of error (e.g., 'ToolValidationError', 'ToolExecutionError', etc.)"
    )
    details: Any | None = Field(
        None, description="Additional context/details about the error"
    )
    retryable: bool = Field(False, description="Whether the error can be retried")
    tool_name: str | None = Field(
        None, description="Name of the tool that failed (if applicable)"
    )
    inputs: dict[str, Any] | None = Field(
        None, description="Inputs that caused the error (if applicable)"
    )


class ToolResponse(BaseModel):
    """Response from a tool."""

    name: str
    call_id: str
    result: Any | None = None
    error: ErrorInfo | None = None
    execution_type: ExecutionType = ExecutionType.TOOL
    timestamp: datetime = Field(default_factory=datetime.now)
    metadata: dict[str, Any] = Field(default_factory=dict)


# === LLM PARAMETER MODELS ===
class LLMParams(BaseModel):
    """Configuration for direct LLM service requests."""

    model: str = Field(description="The model identifier to use")
    temperature: float = Field(
        default=0.7, ge=0.0, le=2.0, description="Sampling temperature between 0 and 2"
    )
    messages: list[dict] = Field(
        description="List of message objects for the conversation"
    )
    stream: bool = Field(default=False, description="Whether to stream the response")
    tools: list[dict] | None = Field(
        default=None, description="List of tool definitions available to the model"
    )
    tool_choice: str = Field(
        default="auto", description="How the model should handle tool calls"
    )
    response_format: dict[str, str] | None = Field(
        default=None, description="Format specification for the response"
    )

    # Pydantic v2 config (replaces class Config)
    model_config = ConfigDict(extra="allow")

    @classmethod
    def from_config(
        cls, config: dict, messages: list[dict], stream: bool = False
    ) -> "LLMParams":
        """Create LLMParams from config dict and messages.

        Args:
            config: Configuration dictionary containing model settings
            messages: List of message objects for the conversation
            stream: Whether to stream the response

        Returns:
            LLMParams instance with validated configuration
        """
        return cls(
            model=config["model"],
            temperature=config.get("temperature", 0.7),
            messages=messages,
            stream=stream,
            tools=config.get("tools"),
            tool_choice=config.get("tool_choice", "auto"),
            response_format=config.get("response_format"),
        )


# === RETRY CONFIGURATION ===
class RetryConfig(BaseModel):
    """Configuration for retry behavior."""

    strategy: RetryStrategy = Field(
        default=RetryStrategy.NONE,
        description="Strategy for retrying failed operations",
    )
    max_retries: int = Field(
        default=3, description="Maximum number of retry attempts (original + retries)"
    )
    delay: float = Field(
        default=1.0, description="Initial delay in seconds between retries"
    )
    backoff_factor: float = Field(
        default=2.0,
        description="Multiplier for delay between retries (for exponential backoff)",
    )
    retry_on_exceptions: list[type[Exception]] | None = Field(
        default=None, description="Specific exceptions that should trigger a retry"
    )
    max_retry_time: float | None = Field(
        default=None, description="Maximum total time in seconds to spend retrying"
    )


class BaseToolInput(BaseModel):
    """Base model for tool input validation."""

    # Pydantic v2 config (replaces class Config)
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    def validate_input(self) -> None:
        """Validate input values. Override in subclasses for custom validation."""
        pass


class StandardErrorResponse(BaseModel):
    """Standard error response format for all API endpoints."""

    error: str
    error_code: str
    details: dict[str, Any] | None = None
    timestamp: datetime
    request_id: str | None = None

    @classmethod
    def create(
        cls,
        error: str,
        error_code: str = "GENERAL_ERROR",
        details: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> "StandardErrorResponse":
        """Create a standard error response."""
        return cls(
            error=error,
            error_code=error_code,
            details=details,
            timestamp=datetime.now(),
            request_id=request_id,
        )
