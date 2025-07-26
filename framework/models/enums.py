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
    # Current OpenAI Models
    GPT_4O = "gpt-4o"
    GPT_4O_MINI = "gpt-4o-mini"
    GPT_4_TURBO = "gpt-4-turbo"
    GPT_4_TURBO_PREVIEW = "gpt-4-turbo-preview"
    GPT_4V = "gpt-4-vision-preview"
    GPT_4 = "gpt-4"
    GPT_3_5_TURBO = "gpt-3.5-turbo"
    GPT_3_5_TURBO_INSTRUCT = "gpt-3.5-turbo-instruct"
    
    # Future/Preview Models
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
    
    @classmethod
    def supports_vision(cls, model: str) -> bool:
        """Check if a model supports vision/image input."""
        vision_models = {
            # Current vision-capable models
            cls.GPT_4O.value,
            cls.GPT_4O_MINI.value,
            cls.GPT_4_TURBO.value,
            cls.GPT_4_TURBO_PREVIEW.value,
            cls.GPT_4V.value,
            # Future vision models
            cls.O3.value,
            cls.GPT_4_1.value,
            cls.GPT_4_1_MINI.value,
            cls.GPT_4_5_PREVIEW.value,
        }
        return model in vision_models
    
    @classmethod
    def is_text_only(cls, model: str) -> bool:
        """Check if a model only supports text input."""
        return not cls.supports_vision(model)
    
    @classmethod
    def get_vision_models(cls) -> list[str]:
        """Get list of models that support vision."""
        return [model for model in cls.get_supported_models() if cls.supports_vision(model)]
    
    @classmethod
    def get_text_only_models(cls) -> list[str]:
        """Get list of models that only support text."""
        return [model for model in cls.get_supported_models() if cls.is_text_only(model)]
    
    @classmethod
    def get_default_vision_model(cls) -> str:
        """Get the default vision model to use when images are detected."""
        return cls.GPT_4O.value
    
    @classmethod 
    def get_default_text_model(cls) -> str:
        """Get the default text-only model for non-vision tasks."""
        return cls.GPT_4_TURBO.value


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


# === VISION ENUMS ===

class VisionDetailLevel(str, Enum):
    """OpenAI vision API detail levels."""
    LOW = "low"
    HIGH = "high"
    AUTO = "auto"


# === OPERATIONAL ENUMS ===

class RetryStrategy(str, Enum):
    """Retry strategy for tool execution."""
    NONE = "none"          # No retries
    FIXED = "fixed"        # Retry with a fixed delay
    EXPONENTIAL = "exponential" # Retry with exponential backoff
    BACKOFF_DELAY = "backoff_delay" # Retry with a fixed delay