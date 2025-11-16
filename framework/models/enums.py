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

    AGENT = "agent"  # Agent execution (master or regular)
    SUB_AGENT = "sub_agent"  # Sub-agent execution
    TOOL = "tool"  # Tool execution
    SUB_TOOL = "sub_tool"  # Sub-tool execution (e.g., progress updates)


# === LLM MODEL ENUMS ===


class SupportedModel:
    """
    Supported LLM models - delegates to MODEL_REGISTRY for single source of truth.
    
    This class provides validation and utility methods while MODEL_REGISTRY
    in framework.llm.model_registry maintains the actual model specifications.
    """

    @classmethod
    def is_valid(cls, model: str) -> bool:
        """Check if a model string is supported."""
        from framework.llm.model_registry import MODEL_REGISTRY
        
        # Check direct match
        if model in MODEL_REGISTRY:
            return True
        
        # Check without provider prefix
        if "/" in model:
            without_prefix = model.split("/", 1)[1]
            if without_prefix in MODEL_REGISTRY:
                return True
        
        # Check with provider prefix
        for registry_key in MODEL_REGISTRY:
            if "/" not in registry_key and registry_key == model:
                return True
            if "/" in registry_key and registry_key.endswith("/" + model):
                return True
        
        return False

    @classmethod
    def get_supported_models(cls) -> list[str]:
        """Get list of all supported model strings (with provider prefix)."""
        from framework.llm.model_registry import MODEL_REGISTRY
        
        # Return only models with provider/ prefix for consistency
        return [key for key in MODEL_REGISTRY.keys() if "/" in key]

    @classmethod
    def supports_vision(cls, model: str) -> bool:
        """Check if a model supports vision/image input."""
        # Vision-capable model patterns
        vision_patterns = [
            "gpt-4o",
            "gpt-4-turbo",
            "gpt-4-vision",
            "o3",
            "gpt-4.1",
            "gpt-4.5",
            "gpt-5",
            "grok-",  # All Grok models support vision
            "claude-3",  # Claude 3 series
            "claude-sonnet-4",
            "claude-opus-4",
            "gemini-pro-vision",
            "gemini-1.5",
        ]
        
        # Normalize model name (remove provider prefix)
        model_name = model.split("/")[-1] if "/" in model else model
        
        return any(pattern in model_name for pattern in vision_patterns)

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
        return "openai/gpt-4o"

    @classmethod
    def get_default_text_model(cls) -> str:
        """Get the default text-only model for non-vision tasks."""
        return "openai/gpt-4o-mini"

    @classmethod
    def get_provider_models(cls, provider: str) -> list[str]:
        """Get all models for a specific provider."""
        from framework.llm.model_registry import MODEL_REGISTRY
        
        return [key for key in MODEL_REGISTRY.keys() if key.startswith(f"{provider}/")]

    @classmethod
    def normalize_model_name(cls, model: str) -> str:
        """Ensure model name is in LiteLLM format (provider/model)."""
        # Already has provider prefix
        if "/" in model:
            return model

        # Try to find in registry with provider prefix
        from framework.llm.model_registry import MODEL_REGISTRY
        
        for registry_key in MODEL_REGISTRY:
            if "/" in registry_key and registry_key.endswith("/" + model):
                return registry_key
        
        # Fallback: assume OpenAI
        return f"openai/{model}"


# === VISUAL & UI ENUMS ===


class VisualTreatment(str, Enum):
    """Visual treatment for UI components."""

    NEUTRAL = "neutral"  # Gray icon, neutral background
    SUCCESS = "success"  # Green icon, neutral background
    ERROR = "error"  # Red icon, neutral background
    ACTIVE = "active"  # Blue icon + animation, neutral background
    WARNING = "warning"  # Yellow/orange icon, neutral background
    INFO = "info"  # Blue icon (no animation), neutral background


class IconVariant(str, Enum):
    """Icon variant types for visual styling."""

    OUTLINE = "outline"
    SOLID = "solid"


class IconType(str, Enum):
    """Icon type for distinguishing between Heroicons and custom SVGs."""

    HEROICON = "heroicon"  # Default - uses Heroicon library on frontend
    CUSTOM = "custom"  # Custom SVG from /assets/icons/tools/{icon}.svg
    PROVIDER = "provider"  # LLM provider icon from /assets/icons/providers/{icon}_white.svg
    EMOJI = "emoji"  # Unicode emoji character
    URL = "url"  # Full URL to external icon resource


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


class AnimationType(str, Enum):
    """Animation types for icons and UI elements."""

    # Static/Completed
    NONE = "none"
    STATIC = "static"

    # Rotation
    SPIN_SLOW = "spin_slow"
    SPIN_FAST = "spin_fast"
    STEPS_ROTATE = "steps_rotate"
    GLOBE_3D = "globe_3d"
    ROTATE_BOUNCE = "rotate_bounce"

    # Pulsing/Scaling
    PULSE_SUBTLE = "pulse_subtle"
    PULSE_DEFAULT = "pulse_default"
    BREATHE = "breathe"
    FADE_SCALE = "fade_scale"
    HEARTBEAT = "heartbeat"
    GLOW_PULSE = "glow_pulse"

    # Motion
    FLOAT = "float"
    ORBIT = "orbit"
    SWING = "swing"
    WOBBLE = "wobble"
    SHAKE = "shake"

    # Transformations
    FLIP = "flip"
    SHIMMER = "shimmer"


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

    NONE = "none"  # No retries
    FIXED = "fixed"  # Retry with a fixed delay
    EXPONENTIAL = "exponential"  # Retry with exponential backoff
    BACKOFF_DELAY = "backoff_delay"  # Retry with a fixed delay
