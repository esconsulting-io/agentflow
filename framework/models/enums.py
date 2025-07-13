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