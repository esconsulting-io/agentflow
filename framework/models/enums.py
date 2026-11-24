"""
Consolidated Enumerations - Radically Simplified

All enum definitions used throughout the framework.
Designed from first principles for simplicity, robustness, and extensibility.
"""

from enum import Enum
from typing import Any

from framework.vision.types import VISION_FILE_TYPES

# === CORE MESSAGE & EXECUTION ENUMS ===

# Key stamped on parent-agent continuation messages injected mid-task into a
# sub-agent's working history (see ``Agent`` injection loop). The LLM layer
# strips it before the provider call; hydration retention reads it to tell a
# system-authored continuation from a real user turn. Defined on this low,
# dependency-free module so both the LLM layer and the agents layer can import
# it without an import cycle.
INJECTED_CONTINUATION_KEY = "_injected_continuation"

# Internal timestamp stamped on the in-memory user-turn message after the raw
# user part is persisted. The prompt mixin uses it to render the live turn with
# the same compact ``<sent_at/>`` anchor the history rebuilder will emit on the
# next request. The LLM layer strips it before provider dispatch.
USER_TURN_STARTED_AT_KEY = "_user_turn_started_at"

# Internal marker on temporary trailing system messages carrying current-turn
# runtime context or steering feedback. Prompt-cache placement skips them
# because they are deliberately outside the persisted history prefix; provider
# dispatch strips the marker like the other internal message keys.
ACTIVE_TURN_RUNTIME_CONTEXT_KEY = "_active_turn_runtime_context"

# Internal sidecar on the artifact validation message the next model call must answer: the
# rejected artifact exactly as the model wrote it ("" when none is quoted). The request
# builder renders it after the message for that one call; it is never stored in conversation
# history, summarized or replayed, and the LLM layer strips it before dispatch.
PENDING_ARTIFACT_CORRECTION_KEY = "_pending_artifact_correction"

# Internal sidecar on tool messages whose content is a compact cached-result
# summary. Hydration retention must not replace the summary because it carries
# the durable cache reference; the LLM layer strips this sidecar before dispatch.
CACHED_TOOL_RESULT_KEY = "cached_tool_result"

# Sidecar key stamped on the system message dict by the prompt mixin when the
# system prompt has stable prefixes followed by per-user/session-volatile text.
# Its value is an int offset, or a tuple of int offsets, into the joined
# ``content`` string. The Anthropic cache helper is the sole reader: it splits
# ``content`` at these offsets so stable prefixes become cross-user or
# tenant-shareable cached blocks and per-user identity/memory stays outside
# them. Every dispatch path strips the key before the provider call. Defined on
# this low, dependency-free module so both the LLM layer and the agents layer can
# import it without an import cycle.
SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY = "_cache_breakpoint_offset"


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


# === HEADLESS CONVERSATION ORIGINS ===

# Conversation origin types for turns with no live human client: platform
# background jobs (``system_chat``, e.g. day-at-a-glance) and headless agent
# runs (``agent_chat``, an agent invoked by a scheduler or a service, owning a
# conversation only so its parts, run row and artifacts persist). They are
# separate types so a client can list one without the other.
#
# The rest of the origin-type vocabulary — the full set, the ``Literal`` and the
# filter validators — lives in ``framework.database.base``. These two names and
# their derived set live on this low, dependency-free module so
# ``framework.context.tool_context`` can read them: importing
# ``framework.database.base`` there re-enters the observability layer through
# the database package and cycles back into a half-initialized tool_context.
SYSTEM_CHAT_ORIGIN_TYPE = "system_chat"
AGENT_CHAT_ORIGIN_TYPE = "agent_chat"

# These turns cannot answer an approval or question prompt in-turn, their
# kickoff message is machine-authored (so no memory write by default), and they
# are excluded from conversation recall and past-conversation search.
NON_INTERACTIVE_ORIGIN_TYPES = frozenset({SYSTEM_CHAT_ORIGIN_TYPE, AGENT_CHAT_ORIGIN_TYPE})
NON_INTERACTIVE_ORIGIN_TYPE_FILTER = ",".join(sorted(NON_INTERACTIVE_ORIGIN_TYPES))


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


# === OPERATIONAL ENUMS ===


class RetryStrategy(str, Enum):
    """Retry strategy for tool execution."""

    NONE = "none"  # No retries
    FIXED = "fixed"  # Retry with a fixed delay
    EXPONENTIAL = "exponential"  # Retry with exponential backoff
