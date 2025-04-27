from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field
from pydantic_ai import Agent, Tool, ModelRetry
from pydantic_ai.exceptions import AgentRunError, ModelHTTPError, UnexpectedModelBehavior

class ToolError(BaseModel):
    """Structured error reporting for tool failures."""
    tool_name: str = Field(description="Name of the tool that failed")
    error_type: str = Field(description="Type of error (e.g., 'VALIDATION', 'EXECUTION', 'TIMEOUT', 'UNKNOWN')")
    message: str = Field(description="Detailed error message or original exception string")
    inputs: Optional[Dict[str, Any]] = Field(default=None, description="Inputs provided to the tool that caused the failure")
    is_retryable: bool = Field(default=True, description="Indicates if this specific tool error might be resolved by a retry")
    context: Optional[Dict[str, Any]] = Field(default=None, description="Additional context about the error")

class AgentError(BaseModel):
    """Error model for agent interactions."""
    error_type: str = Field(description="The type of error that occurred")
    error_message: str = Field(description="Detailed error message")
    context: Dict[str, Any] = Field(description="Additional context about the error")
    retryable: bool = Field(description="Whether this error can be retried")
    max_retries: int = Field(description="Maximum number of retries for this error type")
    retry_delay: float = Field(description="Delay in seconds before retrying")

    @classmethod
    def from_pydantic_ai_error(cls, error: Exception) -> 'AgentError':
        """Create an AgentError from a pydanticAI error."""
        if isinstance(error, ModelHTTPError):
            return cls(
                error_type="MODEL_HTTP_ERROR",
                error_message=str(error),
                context={"status_code": getattr(error, "status_code", None)},
                retryable=True,
                max_retries=3,
                retry_delay=1.0
            )
        elif isinstance(error, UnexpectedModelBehavior):
            return cls(
                error_type="UNEXPECTED_MODEL_BEHAVIOR",
                error_message=str(error),
                context={},
                retryable=True,
                max_retries=2,
                retry_delay=0.5
            )
        elif isinstance(error, AgentRunError):
            return cls(
                error_type="AGENT_RUN_ERROR",
                error_message=str(error),
                context={},
                retryable=False,
                max_retries=0,
                retry_delay=0
            )
        else:
            return cls(
                error_type=type(error).__name__,
                error_message=str(error),
                context={},
                retryable=True,
                max_retries=3,
                retry_delay=1.0
            )

class RetryStrategy(BaseModel):
    """Retry strategy for agent interactions."""
    current_retry: int = Field(default=0)
    max_retries: int = Field(default=3)
    base_delay: float = Field(default=1.0)
    max_delay: float = Field(default=10.0)
    exponential_backoff: bool = Field(default=True)
    error_history: List[AgentError] = Field(default_factory=list)

    def should_retry(self, error: AgentError) -> bool:
        """Determine if we should retry based on the error and current state."""
        if not error.retryable:
            return False
        if self.current_retry >= min(error.max_retries, self.max_retries):
            return False
        return True

    def get_next_delay(self) -> float:
        """Calculate the next delay using exponential backoff if enabled."""
        if not self.exponential_backoff:
            return self.base_delay
        
        delay = self.base_delay * (2 ** self.current_retry)
        return min(delay, self.max_delay)

    def record_error(self, error: AgentError):
        """Record an error and increment the retry counter."""
        self.error_history.append(error)
        self.current_retry += 1

    def reset(self):
        """Reset the retry state."""
        self.current_retry = 0
        self.error_history = [] 