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
    """Supported LLM models across multiple providers via LiteLLM."""
    
    # === OpenAI Models (via LiteLLM format) ===
    OPENAI_GPT_4O = "openai/gpt-4o"
    OPENAI_GPT_4O_MINI = "openai/gpt-4o-mini"
    OPENAI_GPT_4_TURBO = "openai/gpt-4-turbo"
    OPENAI_GPT_4_TURBO_PREVIEW = "openai/gpt-4-turbo-preview"
    OPENAI_GPT_4V = "openai/gpt-4-vision-preview"
    OPENAI_GPT_4 = "openai/gpt-4"
    OPENAI_GPT_3_5_TURBO = "openai/gpt-3.5-turbo"
    OPENAI_GPT_3_5_TURBO_INSTRUCT = "openai/gpt-3.5-turbo-instruct"
    # OpenAI GPT-5 series
    OPENAI_GPT_5 = "openai/gpt-5"
    OPENAI_GPT_5_MINI = "openai/gpt-5-mini"
    OPENAI_GPT_5_NANO = "openai/gpt-5-nano"
    
    # OpenAI Future/Preview Models
    OPENAI_O3 = "openai/o3"
    OPENAI_O4_MINI = "openai/o4-mini"
    OPENAI_GPT_4_1 = "openai/gpt-4.1"
    OPENAI_GPT_4_1_MINI = "openai/gpt-4.1-mini"
    OPENAI_GPT_4_1_NANO = "openai/gpt-4.1-nano"
    OPENAI_GPT_4_5_PREVIEW = "openai/gpt-4.5-preview"
    
    # === XAI Grok Models ===
    XAI_GROK_BETA = "xai/grok-beta"
    XAI_GROK_2 = "xai/grok-2"
    XAI_GROK_3 = "xai/grok-3"
    XAI_GROK_3_BETA = "xai/grok-3-beta"
    XAI_GROK_3_MINI_BETA = "xai/grok-3-mini-beta"
    XAI_GROK_4 = "xai/grok-4"
    
    # === Anthropic Claude Models ===
    ANTHROPIC_CLAUDE_3_5_SONNET = "anthropic/claude-3-5-sonnet-20241022"
    ANTHROPIC_CLAUDE_3_5_HAIKU = "anthropic/claude-3-5-haiku-20241022"
    ANTHROPIC_CLAUDE_3_OPUS = "anthropic/claude-3-opus-20240229"
    ANTHROPIC_CLAUDE_3_SONNET = "anthropic/claude-3-sonnet-20240229"
    ANTHROPIC_CLAUDE_3_HAIKU = "anthropic/claude-3-haiku-20240307"
    # Claude 4 series
    ANTHROPIC_CLAUDE_SONNET_4 = "anthropic/claude-sonnet-4-20250514"
    ANTHROPIC_CLAUDE_OPUS_4 = "anthropic/claude-opus-4-20250522"
    ANTHROPIC_CLAUDE_OPUS_4_1 = "anthropic/claude-opus-4.1-20250805"
    
    # === Google Models ===
    GOOGLE_GEMINI_PRO = "gemini/gemini-pro"
    GOOGLE_GEMINI_PRO_VISION = "gemini/gemini-pro-vision"
    GOOGLE_GEMINI_1_5_FLASH = "gemini/gemini-1.5-flash"
    GOOGLE_GEMINI_1_5_PRO = "gemini/gemini-1.5-pro"
    
    # === High-Speed Providers ===
    GROQ_LLAMA2_70B = "groq/llama2-70b-4096"
    GROQ_MIXTRAL_8X7B = "groq/mixtral-8x7b-32768"
    TOGETHER_LLAMA2_70B = "together_ai/llama-2-70b-chat"
    
    # === Local Models ===
    OLLAMA_LLAMA2 = "ollama/llama2"
    OLLAMA_CODELLAMA = "ollama/codellama"
    OLLAMA_MISTRAL = "ollama/mistral"
    

    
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
            # OpenAI vision-capable models (LiteLLM format)
            cls.OPENAI_GPT_4O.value,
            cls.OPENAI_GPT_4O_MINI.value,
            cls.OPENAI_GPT_4_TURBO.value,
            cls.OPENAI_GPT_4_TURBO_PREVIEW.value,
            cls.OPENAI_GPT_4V.value,
            cls.OPENAI_O3.value,
            cls.OPENAI_GPT_4_1.value,
            cls.OPENAI_GPT_4_1_MINI.value,
            cls.OPENAI_GPT_4_5_PREVIEW.value,
            cls.OPENAI_GPT_5.value,
            cls.OPENAI_GPT_5_MINI.value,
            cls.OPENAI_GPT_5_NANO.value,
            
            # XAI Grok vision models
            cls.XAI_GROK_BETA.value,
            cls.XAI_GROK_2.value,
            cls.XAI_GROK_3.value,
            cls.XAI_GROK_3_BETA.value,
            cls.XAI_GROK_3_MINI_BETA.value,
            cls.XAI_GROK_4.value,
            
            # Anthropic Claude vision models
            cls.ANTHROPIC_CLAUDE_3_5_SONNET.value,
            cls.ANTHROPIC_CLAUDE_3_OPUS.value,
            cls.ANTHROPIC_CLAUDE_3_SONNET.value,
            cls.ANTHROPIC_CLAUDE_SONNET_4.value,
            cls.ANTHROPIC_CLAUDE_OPUS_4.value,
            cls.ANTHROPIC_CLAUDE_OPUS_4_1.value,
            
            # Google vision models
            cls.GOOGLE_GEMINI_PRO_VISION.value,
            cls.GOOGLE_GEMINI_1_5_FLASH.value,
            cls.GOOGLE_GEMINI_1_5_PRO.value,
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
        return cls.OPENAI_GPT_4O.value
    
    @classmethod 
    def get_default_text_model(cls) -> str:
        """Get the default text-only model for non-vision tasks."""
        return cls.OPENAI_GPT_4O_MINI.value
        
    @classmethod
    def get_provider_models(cls, provider: str) -> list[str]:
        """Get all models for a specific provider."""
        provider_models = []
        for model in cls.get_supported_models():
            if model.startswith(f"{provider}/"):
                provider_models.append(model)
        return provider_models
    
    @classmethod
    def normalize_model_name(cls, model: str) -> str:
        """Ensure model name is in LiteLLM format."""
        # All models should already be in provider/model format
        if "/" in model:
            return model
        
        # For any model without provider prefix, assume OpenAI (fallback only)
        return f"openai/{model}"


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
    NONE = "none"          # No retries
    FIXED = "fixed"        # Retry with a fixed delay
    EXPONENTIAL = "exponential" # Retry with exponential backoff
    BACKOFF_DELAY = "backoff_delay" # Retry with a fixed delay