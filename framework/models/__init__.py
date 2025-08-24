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
from .core_models import (
    BaseAgentInfo,
    ToolInfoResponse,
    HistoryMessage,
    ToolRequest,
    ToolResponse,
    LLMParams,
    RetryConfig
)
from .agent_models import (
    QueryRewriterConfig,
    RerankerConfig,
    PlanningConfig,
    ReasoningConfig,
    ReflectionConfig,
    RetrievalConfig,
    KnowledgeConfig,
    AgentConfig,
    AgentInfo,
    AgentInfoResponse,
    SubAgentInfo,
    SubAgentInfoResponse
)
from .enums import (
    MessageRole,
    ExecutionType,
    VisualTreatment,
    IconVariant,
    IconColor,
    AnimationType,
    RetryStrategy,
    FileType,
    SupportedModel,
    VisionDetailLevel
)
from .executable import (
    Executable,
    Event,
    EventType,
    is_executable,
    get_executable_role
)

# Re-export all imported classes with explicit listing (prevents namespace pollution)
__all__ = [
    # Core Models
    'BaseAgentInfo',
    'ToolInfoResponse', 
    'HistoryMessage',
    'ToolRequest',
    'ToolResponse',
    'LLMParams',
    'RetryConfig',
    
    # Agent Models
    'QueryRewriterConfig',
    'RerankerConfig',
    'PlanningConfig',
    'ReasoningConfig',
    'ReflectionConfig',
    'RetrievalConfig',
    'KnowledgeConfig',
    'AgentConfig',
    'AgentInfo',
    'AgentInfoResponse',
    'SubAgentInfo',
    'SubAgentInfoResponse',
    
    # Enums  
    'MessageRole',
    'ExecutionType', 
    'VisualTreatment',
    'IconVariant',
    'IconColor',
    'AnimationType',
    'RetryStrategy',
    'FileType',
    'SupportedModel',
    'VisionDetailLevel',
    
    # Executable Protocol & Event System
    'Executable',
    'Event',
    'EventType', 
    'is_executable',
    'get_executable_role',
] 