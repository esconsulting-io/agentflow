"""
Consolidated Enumerations - Radically Simplified

All enum definitions used throughout the framework.
Designed from first principles for simplicity, robustness, and extensibility.
"""

from enum import Enum


# === CORE MESSAGE & EXECUTION ENUMS ===

class MessageRole(str, Enum):
    """Standard roles used in chat messages."""
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


# === THREE-FIELD STATUS SYSTEM ===

class ChunkStage(str, Enum):
    """
    FIELD 1: Execution Phase - "What phase of execution is this?"
    Always present on every chunk.
    """
    START = "start"        # Beginning execution
    INPUT = "input"        # Processing input parameters
    PROGRESS = "progress"  # Working on the task (with updates)
    RESULT = "result"      # Producing output/response
    END = "end"           # Wrapping up execution


class ChunkState(str, Enum):
    """
    FIELD 2: Execution State - "Is it still running?"
    Always present on every chunk.
    """
    PENDING = "pending"      # Waiting to start
    ACTIVE = "active"        # Currently running
    COMPLETE = "complete"    # Finished (success or failure)
    CANCELLED = "cancelled"  # Stopped early by user
    TIMEOUT = "timeout"      # Ran too long and stopped


class ChunkStatus(str, Enum):
    """
    FIELD 3: Result Quality - "How did it go?"
    Only set when there's something to assess.
    """
    SUCCESS = "success"      # Worked perfectly
    WARNING = "warning"      # Worked but had issues
    ERROR = "error"          # Failed to work
    PARTIAL = "partial"      # Some parts worked, others didn't
    NEUTRAL = "neutral"      # No quality assessment yet


# === CALL TRACKING ===

class ExecutionType(str, Enum):
    """Simple call type identification."""
    AGENT = "agent"        # Agent execution (master or regular)
    SUB_AGENT = "sub_agent"  # Sub-agent execution
    TOOL = "tool"          # Tool execution
    SUB_TOOL = "sub_tool"  # Sub-tool execution (e.g., progress updates)


# === VISUAL & UI ENUMS ===

class VisualTreatment(str, Enum):
    """Visual treatment for UI components."""
    NEUTRAL = "neutral"      # Gray icon, neutral background
    SUCCESS = "success"      # Green icon, neutral background  
    ERROR = "error"          # Red icon, neutral background
    ACTIVE = "active"        # Blue icon + animation, neutral background
    WARNING = "warning"      # Yellow/orange icon, neutral background
    INFO = "info"            # Blue icon (no animation), neutral background


class IconVariant(str, Enum):
    """Icon variant types for visual styling."""
    OUTLINE = "outline"
    SOLID = "solid"


class IconColor(str, Enum):
    """Icon color hints from backend."""
    BLUE = "blue"
    GREEN = "green" 
    RED = "red"
    YELLOW = "yellow"
    GRAY = "gray"
    PURPLE = "purple"
    INDIGO = "indigo"
    ORANGE = "orange"


# === OPERATIONAL ENUMS ===

class RetryStrategy(str, Enum):
    """Retry strategy for tool execution."""
    NONE = "none"          # No retries
    FIXED = "fixed"        # Retry with a fixed delay
    EXPONENTIAL = "exponential" # Retry with exponential backoff
    BACKOFF_DELAY = "backoff_delay" # Retry with a fixed delay