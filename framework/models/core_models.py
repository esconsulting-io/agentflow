"""
Core Models

Internal models used throughout the framework for tool/agent execution.
These are NOT exposed via the API - see api_models.py for API contracts.
"""

import uuid
from datetime import datetime
from typing import Any, List, Dict, Optional, Type
from pydantic import BaseModel, Field, validator

from .enums import RetryStrategy, MessageRole, ExecutionType, SupportedModel

# === CORE MESSAGE MODELS ===
class BaseAgentInfo(BaseModel):
    """Base model for agent information."""
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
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
    tool_results: Optional[List["ToolResponse"]] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None
    parent_call_id: Optional[str] = None  # Track parent call for nesting
    call_depth: Optional[int] = 0  # Track nesting depth
    timestamp: Optional[datetime] = Field(default_factory=datetime.now)
    conversation_id: Optional[str] = None  # Track conversation across the system
    error: Optional[Dict[str, Any]] = None


# === REQUEST/RESPONSE MODELS ===
class AgentRequest(BaseModel):
    """Request to an agent via API."""
    message: str
    message_id: str  # Required for message tracking
    enabled_tools: List[str] = []
    history: List[HistoryMessage] = []
    stream: bool = True
    verbose: bool = False  # Control start event emission
    context: Optional[Dict[str, Any]] = None
    conversation_id: str  # Required for conversation tracking
    error: Optional[Dict[str, Any]] = None
    
    # LLM overrides
    model_override: Optional[str] = None
    temperature_override: Optional[float] = None
    
    # Capability overrides for master agent
    enable_retrieval: Optional[bool] = None
    enable_planning: Optional[bool] = None  
    enable_reasoning: Optional[bool] = None
    enable_reflection: Optional[bool] = None
    
    @validator('model_override')
    def validate_model_override(cls, v):
        """Validate that model_override is a supported model."""
        if v is not None and not SupportedModel.is_valid(v):
            supported_models = SupportedModel.get_supported_models()
            raise ValueError(
                f"Unsupported model '{v}'. "
                f"Supported models are: {', '.join(supported_models)}"
            )
        return v


class ToolRequest(BaseModel):
    """Request to a tool."""

    name: str
    arguments: Dict[str, Any]
    call_id: str = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:8]}")
    parent_call_id: Optional[str] = None
    call_depth: Optional[int] = 0
    timestamp: Optional[datetime] = Field(default_factory=datetime.now)
    conversation_id: Optional[str] = None


class ErrorInfo(BaseModel):
    """Standardized error information for all error types."""
    message: str = Field(description="Detailed error message")
    type: str = Field(description="Type of error (e.g., 'ToolValidationError', 'ToolExecutionError', etc.)")
    details: Optional[Any] = Field(None, description="Additional context/details about the error")
    retryable: bool = Field(False, description="Whether the error can be retried")
    tool_name: Optional[str] = Field(None, description="Name of the tool that failed (if applicable)")
    inputs: Optional[Dict[str, Any]] = Field(None, description="Inputs that caused the error (if applicable)")


class ToolResponse(BaseModel):
    """Response from a tool."""

    name: str
    call_id: str
    result: Optional[Any] = None
    error: Optional[ErrorInfo] = None
    execution_type: ExecutionType = ExecutionType.TOOL
    timestamp: datetime = Field(default_factory=datetime.now)
    metadata: Dict[str, Any] = Field(default_factory=dict)


# === LLM PARAMETER MODELS ===
class LLMParams(BaseModel):
    """Configuration for direct LLM service requests."""
    model: str = Field(description="The model identifier to use")
    temperature: float = Field(
        default=0.7,
        ge=0.0,
        le=2.0,
        description="Sampling temperature between 0 and 2"
    )
    messages: List[Dict] = Field(description="List of message objects for the conversation")
    stream: bool = Field(
        default=False,
        description="Whether to stream the response"
    )
    tools: Optional[List[Dict]] = Field(
        default=None,
        description="List of tool definitions available to the model"
    )
    tool_choice: str = Field(
        default="auto",
        description="How the model should handle tool calls"
    )
    response_format: Optional[Dict[str, str]] = Field(
        default=None,
        description="Format specification for the response"
    )

    class Config:
        extra = "allow"  # Allow extra fields for model-specific parameters

    @classmethod
    def from_config(cls, config: Dict, messages: List[Dict], stream: bool = False) -> "LLMParams":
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
            response_format=config.get("response_format")
        )
        

# === RETRY CONFIGURATION ===
class RetryConfig(BaseModel):
    """Configuration for retry behavior."""
    strategy: RetryStrategy = Field(
        default=RetryStrategy.NONE,
        description="Strategy for retrying failed operations"
    )
    max_retries: int = Field(
        default=3,
        description="Maximum number of retry attempts (original + retries)"
    )
    delay: float = Field(
        default=1.0,
        description="Initial delay in seconds between retries"
    )
    backoff_factor: float = Field(
        default=2.0,
        description="Multiplier for delay between retries (for exponential backoff)"
    )
    retry_on_exceptions: Optional[List[Type[Exception]]] = Field(
        default=None,
        description="Specific exceptions that should trigger a retry"
    )
    max_retry_time: Optional[float] = Field(
        default=None,
        description="Maximum total time in seconds to spend retrying"
    )

class BaseToolInput(BaseModel):
    """Base model for tool input validation."""
    class Config:
        extra = "forbid"  # Prevent extra fields by default
        validate_assignment = True  # Validate on assignment

    def validate_input(self) -> None:
        """Validate input values. Override in subclasses for custom validation."""
        pass

class StandardErrorResponse(BaseModel):
    """Standard error response format for all API endpoints."""
    error: str
    error_code: str
    details: Optional[Dict[str, Any]] = None
    timestamp: datetime
    request_id: Optional[str] = None
    
    @classmethod
    def create(
        cls,
        error: str,
        error_code: str = "GENERAL_ERROR",
        details: Optional[Dict[str, Any]] = None,
        request_id: Optional[str] = None
    ) -> "StandardErrorResponse":
        """Create a standard error response."""
        return cls(
            error=error,
            error_code=error_code,
            details=details,
            timestamp=datetime.now(),
            request_id=request_id
        )