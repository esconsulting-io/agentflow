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


# === LLM MODEL ENUMS ===

class SupportedModel(str, Enum):
    """Supported OpenAI models (no Anthropic models since we only have OpenAI service)."""
    GPT_4O = "gpt-4o"
    GPT_4O_MINI = "gpt-4o-mini"
    O3 = "o3"
    O4_MINI = "o4-mini"
    GPT_4_1 = "gpt-4.1"
    GPT_4_1_MINI = "gpt-4.1-mini"
    GPT_4_1_NANO = "gpt-4.1-nano"
    GPT_4_5_PREVIEW = "gpt-4.5-preview"
    
    @classmethod
    def is_valid(cls, model: str) -> bool:
        """Check if a model string is supported."""
        return model in cls._value2member_map_
    
    @classmethod
    def get_supported_models(cls) -> list[str]:
        """Get list of all supported model strings."""
        return [model.value for model in cls]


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


# === FILE ATTACHMENT ENUMS ===

class FileType(str, Enum):
    """Supported file types for attachments."""
    TXT = ".txt"
    PDF = ".pdf"
    CSV = ".csv"
    DOCX = ".docx"
    XLSX = ".xlsx"
    JSON = ".json"
    JPG = ".jpg"
    JPEG = ".jpeg"
    PNG = ".png"
    WEBP = ".webp"
    
    @classmethod
    def is_supported(cls, extension: str) -> bool:
        """Check if a file extension is supported."""
        return extension.lower() in cls._value2member_map_
    
    @classmethod
    def get_supported_extensions(cls) -> list[str]:
        """Get list of all supported file extensions."""
        return [ft.value for ft in cls]


# === OPERATIONAL ENUMS ===

class RetryStrategy(str, Enum):
    """Retry strategy for tool execution."""
    NONE = "none"          # No retries
    FIXED = "fixed"        # Retry with a fixed delay
    EXPONENTIAL = "exponential" # Retry with exponential backoff
    BACKOFF_DELAY = "backoff_delay" # Retry with a fixed delay