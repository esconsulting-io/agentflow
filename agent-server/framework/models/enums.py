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


# === UNIVERSAL STATUS SYSTEM ===

class ChunkStatus(str, Enum):
    """
    Universal status system for ALL operations.
    Replaces all scattered status enums throughout the system.
    """
    # Execution States
    PENDING = "pending"          # Pending user approval
    RUNNING = "running"          # Currently executing  
    COMPLETED = "completed"      # Finished successfully
    FAILED = "failed"           # Encountered error
    CANCELLED = "cancelled"      # Cancelled before completion
    TIMEOUT = "timeout"          # Timed out
    QUEUED = "queued"            # Queued for execution
    SKIPPED = "skipped"         # Conditionally skipped



# === UNIVERSAL STAGE SYSTEM ===

class ChunkStage(str, Enum):
    """
    Universal chunk types for streaming protocol.
    Simplified to essential lifecycle phases only.
    """
    START = "start"        # Begin any stage
    INPUT = "input"        # Input from user
    PROGRESS = "progress"  # Progress updates for any stage
    RESULT = "result"      # Streaming content during stage  
    CONTENT = "content"    # Content streaming (for tools that stream content)
    END = "end"            # Complete stage
    ERROR = "error"        # Errors in any stage or system


# === CALL TRACKING ===

class ExecutionType(str, Enum):
    """Simple call type identification."""
    AGENT = "agent"        # Agent execution (master or regular)
    SUB_AGENT = "sub_agent"  # Sub-agent execution
    TOOL = "tool"          # Tool execution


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