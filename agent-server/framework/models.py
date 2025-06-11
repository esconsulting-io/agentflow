import uuid
from datetime import datetime
from enum import Enum
from typing import Any, Type, Optional, List, Dict, AsyncGenerator
import json
from dataclasses import dataclass, field

from pydantic import BaseModel, Field, field_validator, ValidationInfo

from core.config import DEFAULT_AGENT_LLM_CONFIG, DEFAULT_PLANNING_LLM_CONFIG, DEFAULT_REFLECTION_LLM_CONFIG, DEFAULT_THINKING_LLM_CONFIG, DEFAULT_MAX_REFLECTION_ATTEMPTS

# Import FastAPI response classes for our wrappers
from fastapi.responses import StreamingResponse as FastAPIStreamingResponse, JSONResponse


# Configure Pydantic to serialize datetime as ISO strings
class BaseModelWithDatetimeSerialization(BaseModel):
    """Base model with proper datetime serialization for JSON responses."""
    
    class Config:
        json_encoders = {
            datetime: lambda v: v.isoformat() if v else None
        }


# --- Comprehensive Chunk Protocol (Zero Middleware Design) ---

@dataclass
class StreamChunk:
    """Comprehensive chunk structure for streaming with full metadata"""

    # === REQUIRED FIELDS (Order: Non-defaults first) ===
    type: "ChunkType"
    conversation_id: str
    message_id: str
    agent_name: str 
    execution_level: "ExecutionLevel"
    call_id: str 
    root_call_id: str

    # === OPTIONAL / DEFAULTED FIELDS ===
    # Core Content
    content: Optional[str] = None
    role: "MessageRole" = None # Defaulted in __post_init__
    
    # TIMING & SEQUENCING
    timestamp: datetime = field(default_factory=datetime.utcnow)
    global_sequence: int = 0
    agent_sequence: int = 0 
    chunk_id: str = field(default_factory=lambda: f"chunk_{uuid.uuid4().hex[:8]}")
    
    # EXECUTION TRACKING (continued)
    parent_call_id: Optional[str] = None 
    is_final_chunk: bool = False      
    
    # TOOL CALL HIERARCHY
    tool_call_id: Optional[str] = None 
    parent_tool_call_id: Optional[str] = None
    tool_name: Optional[str] = None    
    # Batching identifier for concurrent tool calls initiated together (optional)
    tool_request_batch_id: Optional[str] = None
    
    # ERROR CONTEXT
    error: Optional[Dict[str, Any]] = None
    
    # TYPE-SPECIFIC DATA
    arguments: Optional[Dict[str, Any]] = None
    result: Optional[Any] = None          
    icon: Optional[str] = None            
    
    # AGENT METADATA
    agent_metadata: Dict[str, Any] = field(default_factory=dict)

    # Reflection / answer versioning
    reflection_attempt: Optional[int] = None  # 0 for first candidate answer, increments on each refinement cycle

    def __post_init__(self):
        """Set default role if not provided"""
        if self.role is None:
            # Import here to avoid circular imports if MessageRole defined later or in same file after this class
            # from .models import MessageRole # Or wherever MessageRole is defined
            self.role = MessageRole.ASSISTANT


# --- Core Models ---

class HistoryMessage(BaseModelWithDatetimeSerialization):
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


class AgentRequest(BaseModelWithDatetimeSerialization):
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


class AgentResponse(BaseModelWithDatetimeSerialization):
    """Response from an agent."""

    content: str
    message_id: str = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}")
    tool_results: list["ToolResponse"] = []
    conversation_id: str | None = None
    timestamp: datetime | None = Field(default_factory=datetime.now)
    error: str | None = None
    error_type: str | None = None


class ToolRequest(BaseModelWithDatetimeSerialization):
    """Request to a tool."""

    name: str
    arguments: dict[str, Any]
    call_id: str | None = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:8]}")
    parent_call_id: str | None = None
    call_depth: int | None = 0
    timestamp: datetime | None = Field(default_factory=datetime.now)
    conversation_id: str | None = None  # Link to the parent conversation


class ToolResponse(BaseModelWithDatetimeSerialization):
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


class ExecutionLevel(str, Enum):
    """Execution level indicating where in the agent hierarchy we are."""
    
    MASTER_AGENT = "master_agent"      # Top-level agent execution
    SUB_AGENT = "sub_agent"            # Sub-agent execution  
    STANDARD_TOOL = "standard_tool"    # Regular tool execution


class CallResultStatus(str, Enum):
    """Standardized result statuses for call tracking."""
    
    SUCCESS = "success"  # Operation completed successfully
    ERROR = "error"      # Operation failed


class CallResult(BaseModel):
    """Structured result for call tracking with status and optional metadata."""
    
    status: CallResultStatus
    message: Optional[str] = None
    
    @classmethod
    def success(cls, message: Optional[str] = None) -> 'CallResult':
        """Create a success result."""
        return cls(status=CallResultStatus.SUCCESS, message=message)
    
    @classmethod
    def error(cls, message: Optional[str] = None) -> 'CallResult':
        """Create an error result."""
        return cls(status=CallResultStatus.ERROR, message=message)
    
    def to_legacy_format(self) -> str:
        """Convert to legacy format for backward compatibility."""
        return self.status.value


class ChunkType(str, Enum):
    """Types of chunks in the streaming protocol."""

    # General stream lifecycle
    STREAM_START = "stream_start"
    STREAM_END = "stream_end"
    
    # Content chunks (LLM generated text)
    CONTENT = "content"
    
    # Tool lifecycle
    TOOL_START = "tool_start"
    TOOL_END = "tool_end"
    TOOL_PROGRESS = "tool_progress"  # Tool progress updates for streaming tools
    
    # Agent response lifecycle
    AGENT_RESPONSE_START = "agent_response_start"
    AGENT_RESPONSE_STEP = "agent_response_step"     # Content during response generation
    AGENT_RESPONSE_END = "agent_response_end"       # Response generation complete
    AGENT_RESPONSE_FINAL = "agent_response_final"   # Final response after all processing
    
    # Sub-agent lifecycle
    SUB_AGENT_START = "sub_agent_start"
    SUB_AGENT_STEP = "sub_agent_step"               # Content from sub-agent
    SUB_AGENT_END = "sub_agent_end"
    SUB_AGENT_FINAL_RESPONSE = "sub_agent_final_response"
    
    # Planning lifecycle
    PLANNING_START = "planning_start"
    PLANNING_STEP = "planning_step"                 # Planning content chunks (potentially for BaseAgent if it processes Outcome)
    PLANNING_DATA = "planning_data"                 # Raw data stream from planning LLM
    PLANNING_RESULT = "planning_result"             # Carries final PlanningOutcome
    PLANNING_END = "planning_end"
    
    # Reflection lifecycle
    REFLECTION_START = "reflection_start"
    REFLECTION_STEP = "reflection_step"             # Reflection assessment chunks (potentially for BaseAgent)
    REFLECTION_CRITIQUE_DATA = "reflection_critique_data" # Raw data for critique JSON
    REFLECTION_REFINEMENT_DATA = "reflection_refinement_data" # Raw data for refined answer text
    REFLECTION_RESULT = "reflection_result"         # Carries final ReflectionOutcome
    REFLECTION_END = "reflection_end"
    
    # Thinking lifecycle
    THINKING_START = "thinking_start"
    THINKING_STEP = "thinking_step"                 # Thinking content chunks (potentially for BaseAgent)
    THINKING_DATA = "thinking_data"                 # Raw data stream from thinking LLM
    THINKING_RESULT = "thinking_result"             # Carries final ThinkingOutcome
    THINKING_END = "thinking_end"
    
    # Refinement lifecycle (These might be too granular if reflection handles internal refinement attempts)
    REFINEMENT_START = "refinement_start"
    REFINEMENT_STEP = "refinement_step"             # Refinement content chunks
    REFINEMENT_END = "refinement_end"
    
    # Enhanced reflection phase lifecycle (multi-attempt)
    REFLECTION_PHASE_START = "reflection_phase_start"         # Overall reflection phase begins
    REFLECTION_PHASE_END = "reflection_phase_end"             # Overall reflection phase ends
    REFLECTION_ATTEMPT_START = "reflection_attempt_start"     # Specific attempt starts
    REFLECTION_ATTEMPT_END = "reflection_attempt_end"         # Specific attempt ends
    REFLECTION_MAX_ATTEMPTS = "reflection_max_attempts"       # Max attempts reached
    
    # Enhanced refinement phase lifecycle (multi-attempt)
    REFINEMENT_PHASE_START = "refinement_phase_start"         # Overall refinement phase begins  
    REFINEMENT_PHASE_END = "refinement_phase_end"             # Overall refinement phase ends
    REFINEMENT_ATTEMPT_START = "refinement_attempt_start"     # Specific refinement attempt starts
    REFINEMENT_ATTEMPT_END = "refinement_attempt_end"         # Specific refinement attempt ends
    
    # Error handling
    ERROR = "error"
    
    # Status updates (generic status message from agent/system)
    STATUS = "status"
    
    # System message (for meta-commentary or system-level info not fitting other types)
    SYSTEM = "system" # Added for clarity, can replace some uses of CONTENT with role SYSTEM
    
    # Turn boundaries (for conversation flow)
    TURN_BOUNDARY = "turn_boundary"
    
    # Research tool lifecycle
    RESEARCH_START = "research_start"
    RESEARCH_ITERATION_START = "research_iteration_start"
    RESEARCH_ITERATION_END = "research_iteration_end"
    RESEARCH_QUERY_GENERATION = "research_query_generation"
    RESEARCH_SEARCH_EXECUTION = "research_search_execution"
    RESEARCH_ANALYSIS = "research_analysis"
    RESEARCH_COMPLETION_CHECK = "research_completion_check"
    RESEARCH_SYNTHESIS = "research_synthesis"
    RESEARCH_END = "research_end"
    
    # Research phases (optional)
    RESEARCH_PLANNING_START = "research_planning_start"
    RESEARCH_PLANNING_DATA = "research_planning_data"
    RESEARCH_PLANNING_END = "research_planning_end"
    RESEARCH_THINKING_START = "research_thinking_start"
    RESEARCH_THINKING_DATA = "research_thinking_data"
    RESEARCH_THINKING_END = "research_thinking_end"
    RESEARCH_REFLECTION_START = "research_reflection_start"
    RESEARCH_REFLECTION_DATA = "research_reflection_data"
    RESEARCH_REFLECTION_END = "research_reflection_end"


# --- Universal Status System (CONSOLIDATION) ---

class UniversalStatus(str, Enum):
    """
    Universal status system that consolidates all status enums.
    Replaces PhaseStatus, CallResultStatus, and scattered string status values.
    """
    # Execution States
    PENDING = "pending"          # Defined but not started
    RUNNING = "running"          # Currently executing  
    COMPLETED = "completed"      # Finished successfully
    FAILED = "failed"           # Encountered error
    CANCELLED = "cancelled"      # Cancelled before completion
    TIMEOUT = "timeout"          # Timed out
    
    # Special States
    SKIPPED = "skipped"         # Conditionally skipped
    WAITING = "waiting"         # Waiting for dependency/input
    QUEUED = "queued"          # Queued for execution


# Maintain backward compatibility with PhaseStatus (type alias for UniversalStatus)
PhaseStatus = UniversalStatus


class VisualTreatment(str, Enum):
    """Visual treatment for tool progress phases - separates logic from presentation."""
    NEUTRAL = "neutral"      # Gray icon, neutral background
    SUCCESS = "success"      # Green icon, neutral background  
    ERROR = "error"          # Red icon, neutral background
    ACTIVE = "active"        # Blue icon + animation, neutral background
    WARNING = "warning"      # Yellow/orange icon, neutral background
    INFO = "info"            # Blue icon (no animation), neutral background


# Legacy status mapping for backward compatibility
def map_call_result_to_universal(status: CallResultStatus) -> UniversalStatus:
    """Map legacy CallResultStatus to UniversalStatus"""
    mapping = {
        CallResultStatus.SUCCESS: UniversalStatus.COMPLETED,
        CallResultStatus.ERROR: UniversalStatus.FAILED
    }
    return mapping[status]


def map_phase_status_to_universal(status: PhaseStatus) -> UniversalStatus:
    """Map legacy PhaseStatus to UniversalStatus"""
    mapping = {
        PhaseStatus.PENDING: UniversalStatus.PENDING,
        PhaseStatus.RUNNING: UniversalStatus.RUNNING,
        PhaseStatus.COMPLETED: UniversalStatus.COMPLETED,
        PhaseStatus.FAILED: UniversalStatus.FAILED,
        PhaseStatus.CANCELLED: UniversalStatus.CANCELLED,
        PhaseStatus.SKIPPED: UniversalStatus.SKIPPED
    }
    return mapping[status]


# --- Icon Metadata System ---

class IconVariant(str, Enum):
    """Icon variant types for visual styling"""
    OUTLINE = "outline"
    SOLID = "solid"


class IconColor(str, Enum):
    """Icon color hints from backend"""
    BLUE = "blue"
    GREEN = "green" 
    RED = "red"
    YELLOW = "yellow"
    GRAY = "gray"
    PURPLE = "purple"
    INDIGO = "indigo"


@dataclass
class IconSpec:
    """Complete icon specification from backend"""
    icon: str                                   # Icon name identifier
    icon_variant: IconVariant = IconVariant.OUTLINE
    icon_color: Optional[IconColor] = None


# --- Enhanced Tool Progress with Icon Support ---

@dataclass 
class EnhancedToolProgressChunk:
    """
    Enhanced tool progress chunk with unified status and icon support.
    Replaces ToolProgressChunk for new implementations.
    """
    # Required fields (no defaults first)
    tool_call_id: str                           # Associates with specific tool execution
    phase: str                                  # Unique phase identifier ("planning", "search_1", "analysis")
    phase_name: str                             # Human-readable phase name ("Planning", "Web Search", "Gap Analysis")
    status: UniversalStatus                     # Universal status using consolidated enum
    visual: VisualTreatment                     # Visual treatment for frontend
    message: str                                # Detailed status message
    
    # Icon metadata (phase-specific icons can override tool icons)
    icon: Optional[str] = None                  # Phase-specific icon name
    icon_variant: IconVariant = IconVariant.OUTLINE
    icon_color: Optional[IconColor] = None
    
    # Fields with defaults
    type: ChunkType = ChunkType.TOOL_PROGRESS
    metadata: Dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.utcnow)


# --- Enhanced Stream Chunk with Icon Support ---

@dataclass
class EnhancedStreamChunk:
    """Enhanced StreamChunk with complete icon specification support"""

    # === REQUIRED FIELDS (Order: Non-defaults first) ===
    type: "ChunkType"
    conversation_id: str
    message_id: str
    agent_name: str 
    execution_level: "ExecutionLevel"
    call_id: str 
    root_call_id: str

    # === OPTIONAL / DEFAULTED FIELDS ===
    # Core Content
    content: Optional[str] = None
    role: "MessageRole" = None # Defaulted in __post_init__
    
    # TIMING & SEQUENCING
    timestamp: datetime = field(default_factory=datetime.utcnow)
    global_sequence: int = 0
    agent_sequence: int = 0 
    chunk_id: str = field(default_factory=lambda: f"chunk_{uuid.uuid4().hex[:8]}")
    
    # EXECUTION TRACKING (continued)
    parent_call_id: Optional[str] = None 
    is_final_chunk: bool = False      
    
    # TOOL CALL HIERARCHY
    tool_call_id: Optional[str] = None 
    parent_tool_call_id: Optional[str] = None
    tool_name: Optional[str] = None    
    # Batching identifier for concurrent tool calls initiated together (optional)
    tool_request_batch_id: Optional[str] = None
    
    # ERROR CONTEXT
    error: Optional[Dict[str, Any]] = None
    
    # TYPE-SPECIFIC DATA
    arguments: Optional[Dict[str, Any]] = None
    result: Optional[Any] = None          
    
    # ENHANCED ICON METADATA
    icon: Optional[str] = None                  # Icon name identifier
    icon_variant: IconVariant = IconVariant.OUTLINE
    icon_color: Optional[IconColor] = None
    
    # AGENT METADATA
    agent_metadata: Dict[str, Any] = field(default_factory=dict)

    # Reflection / answer versioning
    reflection_attempt: Optional[int] = None  # 0 for first candidate answer, increments on each refinement cycle

    def __post_init__(self):
        """Set default role if not provided"""
        if self.role is None:
            self.role = MessageRole.ASSISTANT

    def to_icon_spec(self) -> Optional[IconSpec]:
        """Convert chunk icon fields to IconSpec"""
        if not self.icon:
            return None
        return IconSpec(
            icon=self.icon,
            icon_variant=self.icon_variant,
            icon_color=self.icon_color
        )


@dataclass 
class ToolProgressChunk:
    """
    Chunk for streaming tool progress updates.
    Allows both standard tools and sub-agents to provide real-time execution phase updates.

    This chunk type is used for:
    1. Standard Tools:
       - Progress updates during tool execution
       - Phase transitions (start/update/complete)
       - Error reporting
       - Visual feedback

    2. Sub-Agents:
       - Progress updates during sub-agent execution
       - Phase transitions in sub-agent workflow
       - Error reporting from sub-agent
       - Visual feedback with proper agent hierarchy

    The client can distinguish between standard tool and sub-agent progress by:
    - tool_call_id: Identifies the specific execution (tool or sub-agent)
    - agent_name: Indicates which agent is reporting progress
    - metadata: Can contain additional context about the progress source

    Fields:
        tool_call_id: Associates with specific tool execution
        phase: Unique phase identifier ("planning", "search_1", "analysis")
        phase_name: Human-readable phase name ("Planning", "Web Search", "Gap Analysis")
        status: Universal status using enum
        visual: Visual treatment for frontend
        message: Detailed status message
        agent_name: Name of the agent that owns the tool
        type: Always ChunkType.TOOL_PROGRESS
        metadata: Additional context for UI consumption
        timestamp: When the progress update was generated
    """
    # Required fields (no defaults first)
    tool_call_id: str                           # Associates with specific tool execution
    phase: str                                  # Unique phase identifier ("planning", "search_1", "analysis")
    phase_name: str                             # Human-readable phase name ("Planning", "Web Search", "Gap Analysis")
    status: PhaseStatus                         # Universal status using enum
    visual: VisualTreatment                     # Visual treatment for frontend
    message: str                                # Detailed status message
    agent_name: Optional[str] = None            # Name of the agent that owns the tool
    
    # Fields with defaults
    type: ChunkType = ChunkType.TOOL_PROGRESS
    metadata: Dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.utcnow)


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
    ENDPOINT_HANDLER = "endpoint_handler"  # Error in API endpoint handling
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
    PLANNING_PHASE = "planning_phase"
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


class DirectLLMParams(BaseModel):  # Use Pydantic instead of dataclass for consistency
    """Configuration for direct LLM service requests."""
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
    def from_config(cls, config: dict, messages: list[dict], stream: bool = False) -> "DirectLLMParams":
        """Create DirectLLMParams from a config dictionary."""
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
        "type": ChunkType.ERROR.value,  # Use .value to get the string value
        "role": MessageRole.SYSTEM.value,  # Add role field with enum value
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
class ReflectionResponse(BaseModel):
    """
    Structured response from the self-reflection/verification LLM call (non-streaming).
    This model should match the JSON object structure requested in DEFAULT_SELF_REFLECTION_PROMPT.
    """
    adequate: bool = Field(..., description="True if the response is generally good and meets all criteria sufficiently. False otherwise.")
    critique: Optional[str] = Field(None, description="If 'adequate' is false, a brief one-sentence explanation of the primary issue. If true, this field can be omitted.")

    @field_validator('critique')
    @classmethod
    def critique_required_if_not_adequate(cls, v: Optional[str], values: 'ValidationInfo') -> Optional[str]:
        data = values.data 
        if 'adequate' in data and not data['adequate']:
            if v is None or not v.strip():
                raise ValueError('critique is required if adequate is false.')
        return v


# --- Reasoning Models ---
class PlanningResponse(BaseModel):
    """
    Structured response from the planning phase (non-streaming).
    Contains parsed planning content with original JSON for backward compatibility.
    """
    requires_plan: bool = Field(..., description="Whether a plan is required")
    thoughts: str = Field(..., description="Initial thoughts or brainstorming notes")
    plan: List[str] = Field(default_factory=list, description="List of planning steps")
    raw_json: str = Field(..., description="Original raw JSON planning content for backward compatibility")
    
    @classmethod
    def from_json_string(cls, json_str: str) -> "PlanningResponse":
        """Create planning response from JSON string."""
        try:
            parsed = json.loads(json_str)
            return cls(
                requires_plan=parsed.get("requires_plan", False),
                thoughts=parsed.get("thoughts", ""),
                plan=parsed.get("plan", []),
                raw_json=json_str
            )
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid planning JSON: {e}") from e


# --- New Outcome Models for Streaming ---
# These models represent the final outcomes from planning, thinking, and reflection phases
# They are different from the Response models above which are for non-streaming use

class PlanningOutcome(BaseModel):
    """Final outcome from a planning phase (for streaming and non-streaming)."""
    requires_plan: bool = Field(default=False, description="Whether a plan is required")
    thoughts: Optional[str] = Field(default=None, description="Initial thoughts or brainstorming notes")
    plan_steps: List[str] = Field(default_factory=list, description="List of planning steps")
    error: Optional[str] = Field(default=None, description="Error message if planning failed")


class ThinkingOutcome(BaseModel):
    """Final outcome from a thinking phase (for streaming and non-streaming)."""
    thoughts: Optional[str] = Field(default=None, description="The thinking content")
    error: Optional[str] = Field(default=None, description="Error message if thinking failed")


class ReflectionOutcome(BaseModel):
    """Final outcome from a reflection phase (for streaming and non-streaming)."""
    is_adequate: bool = Field(default=True, description="Whether the response is adequate")
    critique: Optional[str] = Field(default=None, description="Critique of the response if inadequate")
    refined_response: Optional[str] = Field(default=None, description="Refined response if improvements were made")
    error: Optional[str] = Field(default=None, description="Error message if reflection failed")


class ResearchOutcome(BaseModel):
    """Final outcome from deep research tool."""
    summary: str = Field(description="Comprehensive research summary")
    detailed_findings: List[str] = Field(default_factory=list, description="Detailed findings from research")
    sources: List[Dict[str, Any]] = Field(default_factory=list, description="Source information and citations")
    citations: List[str] = Field(default_factory=list, description="Formatted citations")
    confidence_score: float = Field(description="Overall confidence in research quality (0.0-1.0)")
    iterations_used: int = Field(description="Number of research iterations performed")
    search_queries_tried: List[str] = Field(default_factory=list, description="All search queries attempted")
    knowledge_gaps_identified: List[str] = Field(default_factory=list, description="Remaining knowledge gaps")
    research_metadata: Dict[str, Any] = Field(default_factory=dict, description="Additional research metadata")


# --- Refinement Models ---
# NOTE: Refinement models removed - refinement is now handled by continuing 
# the conversation with critique instead of separate LLM calls


class ThinkingResponse(BaseModel):
    """
    Structured response from the thinking phase (non-streaming).
    Contains the thinking content in a simple format.
    """
    content: str = Field(..., description="The thinking content")
    raw_content: str = Field(..., description="Original raw thinking content for backward compatibility")
    
    @classmethod
    def create(cls, content: str) -> "ThinkingResponse":
        """Create thinking response from content."""
        return cls(
            content=content,
            raw_content=content
        )


# --- Enhanced Response Types for Tools and Agents ---

class StreamingToolResponse(BaseModelWithDatetimeSerialization):
    """Response from a tool execution (streaming result with metadata)."""
    name: str
    call_id: str | None = None
    llm_tool_call_id: str | None = None
    parent_call_id: str | None = None
    conversation_id: str | None = None
    message_id: str | None = None
    timestamp: datetime | None = Field(default_factory=datetime.now)
    stream: Any  # AsyncGenerator - can't type properly in Pydantic, handled at runtime
    metadata: dict[str, Any] = Field(default_factory=dict)
    callable_type: "CallableType"
    
    class Config:
        arbitrary_types_allowed = True


class StreamingAgentResponse(BaseModelWithDatetimeSerialization):
    """Response from an agent execution (streaming result with metadata)."""
    message_id: str = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}")
    conversation_id: str | None = None
    timestamp: datetime | None = Field(default_factory=datetime.now)
    stream: Any  # AsyncGenerator - can't type properly in Pydantic, handled at runtime  
    metadata: dict[str, Any] = Field(default_factory=dict)
    callable_type: "CallableType"
    
    class Config:
        arbitrary_types_allowed = True


class AgentErrorResponse(JSONResponse):
    """Standardized error response for agent endpoints."""
    def __init__(
        self, 
        error_message: str,
        status_code: int = 500,
        error_type: str = "AgentError",
        error_origin: ErrorOrigin = ErrorOrigin.UNKNOWN,
        details: Optional[Any] = None,
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None
    ):
        # Import here to avoid circular imports
        from .enhanced_logger import json_serialize_default
        
        error_chunk = create_error_chunk(
            error_message=error_message,
            error_type=error_type,
            details=details,
            conversation_id=conversation_id,
            message_id=message_id
        )
        # Add error_origin to the chunk
        error_chunk["error_origin"] = error_origin.value
        
        # Use json_serialize_default to handle datetime objects properly
        import json
        content = json.dumps(error_chunk, default=json_serialize_default)
        
        super().__init__(
            status_code=status_code,
            content=content,
            media_type="application/json"
        )

# Add new enums after existing enums

class LLMCallType(str, Enum):
    """Types of LLM calls made by agents."""
    PLANNING_PHASE = "planning_phase"
    REFLECTION_PHASE = "self_reflection_phase"
    THINKING_PHASE = "thinking_phase"
    AGENT_RUN = "agent_run"
    LLM_CONTENT = "llm_content"
    REFINEMENT = "refinement"
    FINAL_RESPONSE = "final_response"  # Final response phase (was COMPLETION)


class ReasoningPhase(str, Enum):
    """Phases of the reasoning process."""
    START = "start"
    PROCESSING = "processing"
    COMPLETE = "complete"
    ERROR = "error"


class ReflectionPhase(str, Enum):
    """Phases of the reflection process."""
    START = "start"
    ASSESSMENT = "assessment"
    COMPLETE = "complete"
    ERROR = "error"


class ReflectionStatus(str, Enum):
    """Status values for reflection completion."""
    APPROVED = "approved"
    MAX_ATTEMPTS_REACHED = "max_attempts_reached"
    ERROR_ASSESSMENT = "error_assessment"
    ERROR_PROCESSING = "error_processing"
    SKIPPED_NO_ASSESSMENT = "skipped_no_assessment"
    SKIPPED_NO_CRITIQUE = "skipped_no_critique"


class AgentPhase(str, Enum):
    """Major phases of agent execution."""
    INITIALIZATION = "initialization"
    PLANNING = "planning"
    MAIN_RESPONSE = "main_response"
    REFLECTION = "reflection"
    COMPLETION = "completion"
    ERROR = "error"


class ExecutionPhase(str, Enum):
    """Major phases of agent execution for timeline tracking."""
    INITIALIZATION = "initialization"
    PLANNING = "planning" 
    INITIAL_RESPONSE = "initial_response"
    RESPONSE = "response"              # General response generation
    TOOL_EXECUTION = "tool_execution"
    THINKING = "thinking"
    REFLECTION = "reflection"
    REFINEMENT = "refinement"
    FINAL_RESPONSE = "final_response"  # Final response phase (was COMPLETION)


class AgentResponseStatus(str, Enum):
    """Status of agent responses throughout their lifecycle."""
    INITIAL = "initial"        # First response from agent (before reflection)
    REFINED = "refined"        # Response after refinement but potentially more reflection to come
    FINAL = "final"           # Truly final response (all reflection attempts complete)
    INCOMPLETE = "incomplete" # Response was interrupted or failed


class TimelineMetadata(BaseModel):
    """Rich metadata for timeline reconstruction."""
    phase: ExecutionPhase
    attempt_number: Optional[int] = None      # For reflection/refinement attempts
    max_attempts: Optional[int] = None        # For reflection/refinement
    parent_attempt: Optional[int] = None      # If this is a sub-operation
    sequence_id: int                          # Monotonic sequence for ordering
    timestamp: datetime = Field(default_factory=datetime.now)
    
    # Execution context
    call_id: Optional[str] = None
    parent_call_id: Optional[str] = None
    agent_name: Optional[str] = None
    
    # Execution context from ContextVars (NEW)
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    run_id: Optional[str] = None
    agent_depth: Optional[int] = None
    
    # Response tracking
    response_status: Optional[AgentResponseStatus] = None
    is_final: bool = False
    
    class Config:
        arbitrary_types_allowed = True


class PlanningConfig(BaseModel):
    """Configuration for planning phase."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_PLANNING_LLM_CONFIG.copy())
    prompt_template: Optional[str] = None
    max_thought_steps: int = 3


class ReflectionConfig(BaseModel):
    """Configuration for self-reflection phase."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_REFLECTION_LLM_CONFIG.copy())
    prompt_template: Optional[str] = None
    max_reflection_attempts: int = Field(default=DEFAULT_MAX_REFLECTION_ATTEMPTS, ge=1, description="Maximum number of reflection attempts before accepting response")


class ThinkingConfig(BaseModel):
    """Configuration for thinking phase."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_THINKING_LLM_CONFIG.copy())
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
    enable_planning: bool = False
    enable_self_reflection: bool = False
    enable_thinking: bool = False
    
    # These will be populated by BaseAgent if enabled
    planning_config: Optional[PlanningConfig] = None 
    reflection_config: Optional[ReflectionConfig] = None
    thinking_config: Optional[ThinkingConfig] = None
    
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

class ToolAPIResponse(BaseModel):
    """Response model for a single tool's details."""
    name: str
    description: str
    inputSchema: dict | None = Field(alias="input_schema_openai", default=None)
    tags: list[str] | None = []
    group: str | None = "Other"
    icon: str | None = None
    agent_name: str | None = None

    class Config:
        populate_by_name = True


class AgentInfoResponse(BaseModel):
    """Response model for basic agent information."""
    name: str
    description: str | None = None
    icon: str | None = None
    tool_count: int = 0


# --- Response Wrapper Classes ---

class StreamingResponse(FastAPIStreamingResponse):
    """Response wrapper for streaming agent responses."""
    def __init__(self, content: AsyncGenerator[str, None]):
        super().__init__(
            content=content,
            media_type="text/event-stream"
        )

class LLMCallParams(BaseModel):
    """Parameters for agent LLM calls with tracking and error handling."""
    messages: List[Dict[str, Any]]
    call_type: LLMCallType
    llm_config: Dict[str, Any]
    parent_call_id: Optional[str] = None
    response_format: Optional[Dict[str, str]] = None
    stream: bool = False
    agent_name: Optional[str] = None
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[str] = None

    @classmethod
    def create(
        cls,
        messages: List[Dict[str, Any]],
        call_type: LLMCallType,
        llm_config: Dict[str, Any],
        parent_call_id: Optional[str] = None,
        response_format: Optional[Dict[str, str]] = None,
        stream: bool = False,
        agent_name: Optional[str] = None,
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None
    ) -> "LLMCallParams":
        """Create LLMCallParams with validation."""
        return cls(
            messages=messages,
            call_type=call_type,
            llm_config=llm_config,
            parent_call_id=parent_call_id,
            response_format=response_format,
            stream=stream,
            agent_name=agent_name,
            conversation_id=conversation_id,
            message_id=message_id,
            tools=tools,
            tool_choice=tool_choice
        )

class NonStreamingResponse(JSONResponse):
    """Non-streaming response model, wrapping response content and metadata."""

    def __init__(
        self, 
        content: str,
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None,
        tool_results: Optional[List[Dict[str, Any]]] = None,
        planning_blocks: Optional[List[Dict[str, Any]]] = None,
        reflection_assessments: Optional[List[Dict[str, Any]]] = None
    ):
        data = {
            "content": content,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "tool_results": tool_results or [],
            "planning_blocks": planning_blocks or [],
            "reflection_assessments": reflection_assessments or []
        }
        super().__init__(content=data)