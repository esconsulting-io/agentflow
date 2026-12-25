"""File types and visual presentation options."""

from enum import Enum

from agentflow_core.image_formats import VISION_FILE_TYPES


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
    PPTX = ".pptx"
    XLS = ".xls"
    XLSX = ".xlsx"
    JSON = ".json"
    JPG = ".jpg"
    JPEG = ".jpeg"
    PNG = ".png"
    WEBP = ".webp"
    HTML = ".html"
    MD = ".md"
    MP4 = ".mp4"
    WEBM = ".webm"
    MP3 = ".mp3"
    WAV = ".wav"
    OGG = ".ogg"
    M4A = ".m4a"
    VTT = ".vtt"

    @classmethod
    def image_types(cls) -> frozenset[str]:
        """File-type values that represent images: the vision image format table."""
        return VISION_FILE_TYPES

    @classmethod
    def is_supported(cls, extension: str) -> bool:
        """Check if a file extension is supported."""
        return extension.lower() in cls._value2member_map_

    @classmethod
    def get_supported_extensions(cls) -> list[str]:
        """Get list of all supported file extensions."""
        return [ft.value for ft in cls]


if not FileType._value2member_map_.keys() >= VISION_FILE_TYPES:
    raise RuntimeError("Every vision image format must be an accepted attachment FileType")
