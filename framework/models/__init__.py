# Framework Models Package
#
# This package contains all Pydantic models organized by concern:
# - core_models: Basic request/response/message models
# - stream_models: Streaming chunk definitions
# - agent_models: Agent configuration and outcome models
# - tool_models: Tool-related models and configurations
# - enums: All enumerations consolidated
# - executable: Executable protocol and event system

# Explicit imports for clear dependencies (no wildcard imports)
from framework.models.agent_models import (
    AgentConfig,
    AgentInfo,
    AgentInfoResponse,
    KnowledgeConfig,
    PlanningConfig,
    QueryRewriterConfig,
    ReasoningConfig,
    ReflectionConfig,
    RerankerConfig,
    RetrievalConfig,
    SubAgentInfo,
    SubAgentInfoResponse,
)
from framework.models.core_models import (
    BaseAgentInfo,
    HistoryMessage,
    LLMParams,
    RetryConfig,
    ToolInfoResponse,
    ToolRequest,
    ToolResponse,
)
from framework.models.enums import (
    AnimationType,
    ExecutionType,
    FileType,
    IconColor,
    IconVariant,
    MessageRole,
    RetryStrategy,
    SupportedModel,
    VisionDetailLevel,
    VisualTreatment,
)
from framework.models.executable import Event, EventType, Executable, get_executable_role, is_executable

# Re-export all imported classes with explicit listing (prevents namespace pollution)
__all__ = [
    # Core Models
    "BaseAgentInfo",
    "ToolInfoResponse",
    "HistoryMessage",
    "ToolRequest",
    "ToolResponse",
    "LLMParams",
    "RetryConfig",
    # Agent Models
    "QueryRewriterConfig",
    "RerankerConfig",
    "PlanningConfig",
    "ReasoningConfig",
    "ReflectionConfig",
    "RetrievalConfig",
    "KnowledgeConfig",
    "AgentConfig",
    "AgentInfo",
    "AgentInfoResponse",
    "SubAgentInfo",
    "SubAgentInfoResponse",
    # Enums
    "MessageRole",
    "ExecutionType",
    "VisualTreatment",
    "IconVariant",
    "IconColor",
    "AnimationType",
    "RetryStrategy",
    "FileType",
    "SupportedModel",
    "VisionDetailLevel",
    # Executable Protocol & Event System
    "Executable",
    "Event",
    "EventType",
    "is_executable",
    "get_executable_role",
]
