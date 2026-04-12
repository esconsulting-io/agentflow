"""
Consolidated Enumerations - Radically Simplified

All enum definitions used throughout the framework.
Designed from first principles for simplicity, robustness, and extensibility.
"""

from enum import Enum
from typing import Any

# === CORE MESSAGE & EXECUTION ENUMS ===


class MessageRole(str, Enum):
    """Standard roles used in chat messages."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


def normalize_role(role: Any) -> str:
    """Extract the string value from a role (enum or plain string).

    Handles MessageRole enums, arbitrary enums with a ``.value`` attribute,
    and plain strings uniformly.
    """
    if hasattr(role, "value"):
        role = role.value
    return str(role)


# === CALL TRACKING ===


class ExecutionType(str, Enum):
    """Simple call type identification."""

    AGENT = "agent"  # Agent execution
    SUB_AGENT = "sub_agent"  # Sub-agent execution
    TOOL = "tool"  # Tool execution
    SUB_TOOL = "sub_tool"  # Sub-tool execution


# === LLM MODEL ENUMS ===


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
    def image_types(cls) -> frozenset[str]:
        """File-type values that represent images (for vision model auto-selection)."""
        return frozenset({cls.JPG.value, cls.JPEG.value, cls.PNG.value, cls.WEBP.value})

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
