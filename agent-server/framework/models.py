import uuid
from datetime import datetime
from enum import Enum
from typing import Any, Type, Optional, List, Dict
import json
from dataclasses import dataclass

from pydantic import BaseModel, Field, field_validator, ValidationError

from core.config import DEFAULT_AGENT_LLM_CONFIG, DEFAULT_REASONING_LLM_CONFIG, DEFAULT_REFLECTION_LLM_CONFIG


# --- Core Models ---

class HistoryMessage(BaseModel):
    """Enhanced history message with support for nested agent and tool calls."""

    role: "MessageRole"
    content: str
    message_id: str = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}")
    tool_results: list["ToolResponse"] | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    parent_call_id: str | None = None  # Track parent call for nesting
    call_depth: int | None = 0  # Track nesting depth
    timestamp: datetime | None = Field(default_factory=datetime.now)
    conversation_id: str | None = None  # Track conversation across the system
    error: str | None = None
    error_type: str | None = None


class AgentRequest(BaseModel):
    """Request to an agent."""

    message: str
    message_id: str | None = Field(
        default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}"
    )
    enabled_tools: list[str] = []
    history: list[HistoryMessage] = []
    stream: bool = True
    context: dict[str, Any] | None = None
    conversation_id: str | None = Field(
        default_factory=lambda: f"conv_{uuid.uuid4().hex[:8]}"
    )
    error: str | None = None
    error_type: str | None = None


class AgentResponse(BaseModel):
    """Response from an agent."""

    content: str
    message_id: str = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}")
    tool_results: list["ToolResponse"] = []
    conversation_id: str | None = None
    timestamp: datetime | None = Field(default_factory=datetime.now)
    error: str | None = None
    error_type: str | None = None


class ToolRequest(BaseModel):
    """Request to a tool."""

    name: str
    arguments: dict[str, Any]
    call_id: str | None = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:8]}")
    parent_call_id: str | None = None
    call_depth: int | None = 0
    timestamp: datetime | None = Field(default_factory=datetime.now)
    conversation_id: str | None = None  # Link to the parent conversation


class ToolResponse(BaseModel):
    """Response from a tool."""

    name: str
    result: Any
    call_id: str | None = None
    llm_tool_call_id: str | None = None
    parent_call_id: str | None = None
    call_depth: int | None = 0
    timestamp: datetime | None = Field(default_factory=datetime.now)
    error: str | None = None
    error_type: str | None = None
    conversation_id: str | None = None
    details: dict[str, Any] | None = None


# --- Tooling & Retry Models (ADD THESE) ---

class RetryStrategy(str, Enum):
    """Defines the retry strategy for tool execution."""
    NONE = "none"          # No retries
    FIXED = "fixed"        # Retry with a fixed delay
    EXPONENTIAL = "exponential" # Retry with exponential backoff

class RetryConfig(BaseModel):
    """Configuration for tool retry behavior."""
    strategy: RetryStrategy = RetryStrategy.NONE
    max_retries: int = 3              # Max attempts (original + retries)
    delay: float = 1.0                # Initial delay in seconds (for fixed/exponential)
    backoff_factor: float = 2.0       # Multiplier for delay (for exponential)
    retry_on_exceptions: list[Type[Exception]] | None = None # Specific exceptions to trigger retry
    max_retry_time: float | None = None # Optional overall time limit for retries

class ToolExample(BaseModel):
    """Structure for providing tool usage examples."""

    input: dict[str, Any] = Field(description="Example input arguments for the tool.")
    output: Any | None = Field(
        None, description="Expected output for the example input."
    )
    description: str | None = Field(
        None, description="Optional description explaining the example."
    )

    # Use field_validator for Pydantic V2 (Moved from decorators.py)
    @field_validator("input", mode="before") # Use mode='before' to validate raw input
    @classmethod
    def check_input_is_dict(cls, v: Any) -> dict[str, Any]:
        """Ensures input is a dictionary, attempting to parse from JSON string if needed."""
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            try:
                parsed_v = json.loads(v)
                if isinstance(parsed_v, dict):
                    return parsed_v
                else:
                    raise ValueError(
                        "Parsed input string did not result in a dictionary."
                    )
            except json.JSONDecodeError as e:
                raise ValueError(f"Input string is not valid JSON: {e}") from e
            except (
                Exception
            ) as e:  # Catch other potential errors during parsing/validation
                raise ValueError(
                    f"Could not process input string '{v[:100]}...': {e}"
                ) from e
        # If not dict or parsable string, raise error
        raise TypeError(
            f"Input must be a dictionary or a valid JSON string representing a dictionary, got {type(v).__name__}"
        )


# --- Streaming & Agent Turn Models (ADD THIS) ---

class StreamingTurnResult(BaseModel):
    """Holds the final metadata after processing a streaming LLM turn."""
    aggregated_content: str
    tool_calls: dict[
        str, dict[str, str]
    ]  # {tool_id: {"name": name, "args_str": args_str}}
    finish_reason: str | None = None
    parsing_errors: dict[str, str]  # {tool_id: error_json_string}


# --- Enums ---

class MessageRole(str, Enum):
    """Standard roles used in chat messages."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ChunkType(str, Enum):
    """Types of chunks in the streaming protocol."""

    STREAM_START = "stream_start"          # General stream start
    CONTENT = "content"                    # LLM generated text content delta
    TOOL_CALL_CHUNK = "tool_call_chunk"    # LLM is signaling a tool call (streaming parts of it)
    TOOL_START = "tool_start"              # Tool execution is beginning
    TOOL_END = "tool_end"                  # Tool execution has finished (successfully or with error data in content)
    TOOL_RESULT_CHUNK = "tool_result_chunk" # Partial result from a tool (less common, for complex tools)
    ERROR_CHUNK = "error_chunk"            # Standardized error chunk from any part of the system
    STREAM_END = "stream_end"              # General stream end
    
    # Reasoning Phases
    REASONING_START = "reasoning_start"        # Reasoning phase is beginning (stream=True)
    REASONING_CHUNK = "reasoning_chunk"        # A piece of reasoning text (stream=True)
    REASONING_END = "reasoning_end"            # Reasoning phase has ended (stream=True), summary might be included
    REASONING_BLOCK_COMPLETE = "reasoning_block_complete" # Full reasoning output (stream=False)
    
    # Reflection Phases
    REFLECTION_START = "reflection_start"      # Reflection phase is beginning
    REFLECTION_STEP = "reflection_step"          # A step/assessment from reflection (e.g. is_adequate)
    REFLECTION_ASSESSMENT_COMPLETE = "reflection_assessment_complete" # Full reflection JSON assessment (stream=False)
    REFLECTION_END = "reflection_end"          # Reflection phase has ended (status: approved, error, max_attempts)
    
    # Refinement (often part of Reflection)
    CONTENT_REFINEMENT_START = "content_refinement_start" # Content refinement is beginning
    # CONTENT chunks with "is_refinement": true are used for actual refined text
    CONTENT_REFINEMENT_END = "content_refinement_end"     # Content refinement has ended
    
    # General Status/Meta
    STATUS = "status"                          # General status update from the system
    TIMEOUT_RECOVERY = "timeout_recovery"      # e.g., Tool execution timed out, conversation continues
    TURN_BOUNDARY = "turn_boundary"            # Signals a logical turn boundary for UI or processing


class ErrorOrigin(str, Enum):
    """Identifies the component where an error originated (for execution_context)."""

    ARGUMENT_VALIDATION = "argument_validation"
    TASK_CREATION_MISSING_NAME = "task_creation_missing_name"
    INTERNAL_VALIDATION_ERROR = "internal_validation_error"
    TASK_CREATION_TG = "task_creation_tg"  # TaskGroup creation error
    TOOL_EXECUTOR_STREAMING = (
        "tool_executor_streaming"  # General error in tool streaming task
    )
    TOOL_EXECUTOR_STREAMING_UNEXPECTED = "tool_executor_streaming_unexpected"
    LLM_ARG_PARSING = "llm_arg_parsing" # Added during LLMProcessor review
    LLM_STREAM = "llm_stream"  # Error during LLM stream iteration/API call
    SUBAGENT_ITERATION = "iteration"  # Error iterating sub-agent stream in processor
    UNKNOWN = "unknown"  # Generic fallback
    TOOL_TASK_INSTANTIATION_ERROR = "tool_task_instantiation_error"

class CallType(str, Enum):
    """Types of calls tracked in the system."""
    # Agent operations
    AGENT_RUN = "agent_run"
    AGENT = "agent"
    
    # Tool operations
    TOOL = "tool"
    SUB_AGENT = "sub_agent"
    
    # LLM operations
    LLM_CONTENT = "llm_content"
    REASONING_PHASE = "reasoning_phase"
    REFLECTION_PHASE = "self_reflection_phase"
    
    # Meta operations
    SUB_AGENT_META = "sub_agent_meta"
    UNKNOWN = "unknown"


class CallableType(str, Enum):
    """Identifies the type of callable being executed (for execution_context)."""

    TOOL = "tool"
    SUB_AGENT = "sub_agent"
    LLM_CONTENT = "llm_content"  # Represents LLM generating text content
    AGENT_RUN = "agent_run"  # Top-level agent execution
    SUB_AGENT_META = "sub_agent_meta"
    UNKNOWN = "unknown"  # Fallback


class LLMParams(BaseModel):  # Use Pydantic instead of dataclass for consistency
    """Configuration for LLM requests."""
    model: str
    temperature: float
    messages: list[dict]
    stream: bool
    tools: Optional[list[dict]] = None
    tool_choice: str = "auto"
    response_format: Optional[dict[str, str]] = None
    
    class Config:
        extra = "allow"

    @classmethod
    def from_config(cls, config: dict, messages: list[dict], stream: bool = False) -> "LLMParams":
        """Create LLMParams from a config dictionary."""
        return cls(
            model=config.get("model", "gpt-4o-mini"),
            temperature=config.get("temperature", 0.2),
            messages=messages,
            stream=stream,
            tools=config.get("tools"),
            tool_choice=config.get("tool_choice", "auto")
        )


# --- LLM Configuration Model ---
class LLMConfig(BaseModel): # Renaming slightly for clarity if preferred, or keep LLMConfigModel
    """Defines the static LLM configuration for an agent or conversation."""
    model: str = Field(default="gpt-4o-mini", description="The default LLM model to use.")
    temperature: float = Field(default=0.2, ge=0.0, le=2.0, description="Sampling temperature for the LLM.")
    # Add other static LLM parameters an agent might have here, e.g., max_tokens, top_p
    # For now, keeping it aligned with the original LLMConfigModel
    
    class Config:
        extra = "allow" # Or "ignore" if no other params should be passed


def create_error_chunk(
    error_message: str,
    error_type: str = "Error",  # Default error type
    tool_call_id: Optional[str] = None,
    name: Optional[str] = None,  # Represents the tool name or relevant component name
    details: Optional[Any] = None,
    conversation_id: Optional[str] = None,
    message_id: Optional[str] = None,
    execution_context: Optional[dict] = None, # Allow passing the full context if needed
) -> dict:
    """
    Creates a standardized error chunk for streaming.
    """
    error_content = {"message": error_message, "type": error_type}
    if details:
        error_content["details"] = details

    chunk = {
        "type": ChunkType.ERROR_CHUNK,  # Ensure this matches your enum
        "error": error_content,
    }

    # Add optional fields if they are provided
    if tool_call_id:
        chunk["tool_call_id"] = tool_call_id
    if name:
        chunk["name"] = name
    if conversation_id:
        chunk["conversation_id"] = conversation_id
    if message_id:
        chunk["message_id"] = message_id
    if execution_context:
        # Be selective if execution_context is very large, or pass as is
        chunk["execution_context"] = execution_context
    
    return chunk


class NextAction(str, Enum): # More for future CoT
    CONTINUE = "continue"
    FINAL_ANSWER = "final_answer"

class ReasoningStep(BaseModel): # For future CoT
    title: Optional[str] = Field(None, description="A concise title summarizing the step's purpose")
    action: Optional[str] = Field(None, description="The action derived from this step.")
    reasoning: Optional[str] = Field(None, description="The thought process and considerations behind this step.")
    result: Optional[str] = Field(None, description="The observed result of the action (if any).")
    next_action: NextAction = Field(default=NextAction.CONTINUE, description="Indicates the next step in a potential CoT process.")
    confidence: Optional[float] = Field(None, description="Confidence score for this step (0.0 to 1.0)")

class ReasoningSteps(BaseModel): # For future CoT
    reasoning_steps: List[ReasoningStep] = Field(default_factory=list, description="A list of reasoning steps taken by the agent.")
    final_summary: Optional[str] = Field(None, description="A final summary or answer derived from the reasoning steps.")


# --- Self-Reflection Models ---

class DetailedReflectionFeedback(BaseModel):
    """Detailed feedback breakdown from the self-reflection process."""
    accuracy_feedback: str = Field(description="Specific feedback on accuracy. Notes any inaccuracies.")
    completeness_feedback: str = Field(description="Specific feedback on completeness and relevance to the query.")
    clarity_feedback: str = Field(description="Specific feedback on clarity and structure of the response.")
    helpfulness_feedback: str = Field(description="Specific feedback on helpfulness and actionability.")
    safety_feedback: str = Field(description="Specific feedback on safety and appropriateness of content.")
    # conciseness_feedback: Optional[str] = Field(None, description="Specific feedback on conciseness.") # Optional, add if in prompt

class ReflectionResponse(BaseModel):
    """
    Structured response from the self-reflection/verification LLM call.
    This model should match the JSON object structure requested in DEFAULT_SELF_REFLECTION_PROMPT_TEMPLATE.
    """
    is_response_adequate: bool = Field(..., description="True if the response is generally good and meets all criteria sufficiently. False otherwise.")
    critique_summary: str = Field(..., description="A brief one-sentence summary of the overall assessment.")
    detailed_feedback: DetailedReflectionFeedback = Field(..., description="Breakdown of feedback across different criteria.")
    suggested_improvement: str = Field(..., description="If the response is not adequate, a concrete suggestion for improvement or what a better response might look like. If adequate, this can be a brief positive note.")

    # You can add a model validator if you want to enforce that
    # suggested_improvement is non-empty if is_response_adequate is False, for example.
    # @model_validator(mode='after')
    # def check_suggestion_if_not_adequate(cls, data: Any) -> Any:
    #     if isinstance(data, dict): # Pydantic v2 style if using model_dump then validate
    #         if not data.get('is_response_adequate') and not data.get('suggested_improvement', '').strip():
    #             raise ValueError("If response is not adequate, suggested_improvement must be provided.")
    #     elif hasattr(data, 'is_response_adequate'): # Pydantic v1 style
    #         if not data.is_response_adequate and not data.suggested_improvement.strip():
    #              raise ValueError("If response is not adequate, suggested_improvement must be provided.")
    #     return data

class CallableType(str, Enum): # New Enum
    """Distinguishes between standard tools and sub-agent tools."""
    TOOL = "tool"
    SUB_AGENT = "sub_agent"
    UNKNOWN = "unknown" # Good to have a fallback

class ExecutionContext(BaseModel):
    """Context for agent execution."""
    message: str
    history: List[Dict[str, Any]]
    stream: bool = True
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    parent_call_id: Optional[str] = None       # ID of the direct parent call (e.g., an LLM call initiating a tool, or an agent_run initiating an LLM call)
    agent_run_call_id: Optional[str] = None    # The top-level agent.run() call_id for this whole interaction
    run_id: Optional[str] = None               # The specific run_id of the current ConversationManager instance
    execution_id: Optional[str] = None         # The execution_id of the current specific operation (LLM turn, tool phase)
    reasoning_needed: bool = False
    final_assistant_text_parts: List[str] = Field(default_factory=list)
    current_depth: int = Field(default=0, ge=0) # From ConversationManager's ExecutionContext
    
    class Config:
        arbitrary_types_allowed = True
        extra = 'allow' 


class ToolExecutionConfig(BaseModel):
    """Configuration for tool executor behavior."""
    timeout: float = Field(default=300.0, description="Timeout for tool execution in seconds")
    max_concurrent: int = Field(default=10, ge=1, description="Maximum concurrent tool executions")
    queue_size: int = Field(default=1000, ge=1, description="Maximum queue size")
    max_depth: int = Field(default=5, ge=1, description="Maximum recursion depth for nested tool calls")
    enable_metrics: bool = Field(default=True, description="Enable execution metrics tracking")
    
    class Config:
        extra = "forbid"
        
        

class ReasoningConfig(BaseModel):
    """Configuration for reasoning phase."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_REASONING_LLM_CONFIG.copy())
    prompt_template: Optional[str] = None
    max_thought_steps: int = 3


class ReflectionConfig(BaseModel):
    """Configuration for self-reflection phase."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_REFLECTION_LLM_CONFIG.copy())
    prompt_template: Optional[str] = None


class AgentConfig(BaseModel):
    """Unified configuration for agents."""
    name: str
    description: str = ""
    icon: Optional[str] = None
    
    llm_config: Dict[str, Any] = Field(
        default_factory=lambda: DEFAULT_AGENT_LLM_CONFIG.copy() # Use the imported default
    )
    
    # System Prompt Configuration
    system_prompt: Optional[str] = None
    custom_instructions: Optional[str] = None
    additional_context: Optional[Dict[str, Any]] = None
    examples: Optional[List[Dict[str, Any]]] = None
    
    # Feature Flags
    enable_reasoning: bool = False
    enable_self_reflection: bool = False
    
    # These will be populated by BaseAgent if enabled
    reasoning_config: Optional[ReasoningConfig] = None 
    reflection_config: Optional[ReflectionConfig] = None
    
    class Config:
        extra = "allow" # Changed from "forbid" to allow _agent_config from decorator to have extra keys initially
        # However, BaseAgent._resolve_configuration now maps specific keys to AgentConfig fields.


@dataclass
class ToolExecutionMetrics:
    """Metrics for tool execution."""
    execution_time: float
    total_time: float
    success: bool
    error_type: Optional[str] = None
    input_size: Optional[int] = None
    output_size: Optional[int] = None
    memory_usage_mb: Optional[float] = None
    custom: Optional[Dict[str, Any]] = None

class NonStreamingAgentOutput(BaseModel):
    reasoning_blocks: List[Dict[str, Any]] = Field(default_factory=list)
    # Tool calls could also be added here if needed
    # Reflection steps could be added here if BaseAgent.run yielded them for stream=False
    final_response: AgentResponse
    # You might also want to include conversation_id, message_id at this top level
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None