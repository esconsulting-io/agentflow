# Framework Models Package
# 
# This package contains all Pydantic models organized by concern:
# - core_models: Basic request/response/message models
# - stream_models: Streaming chunk definitions
# - agent_models: Agent configuration and outcome models  
# - tool_models: Tool-related models and configurations
# - enums: All enumerations consolidated

# Import everything for backward compatibility
from .core_models import *
from .stream_models import (
    MessageChunk,
    create_message_chunk,
    create_error_chunk,
    create_execution_context,
    ToolProgress,
    ExecutionRef,
    DisplayConfig,
    ExecutionType,
    ChunkStage,
    ChunkStatus,
    VisualTreatment
)
from .agent_models import *
from .enums import *

# Re-export key classes that are commonly imported
__all__ = [
    # Core Models
    'HistoryMessage',
    'AgentRequest',
    'ToolRequest',
    'ToolResponse',
    'AgentInfoResponse',
    'ToolInfoResponse',
    
    # Stream Models
    'MessageChunk',
    'create_message_chunk',
    'create_error_chunk',
    'create_execution_context',
    'ToolProgress',
    'ExecutionRef',
    'DisplayConfig',
    
    # Agent Models
    'AgentConfig',
    'KnowledgeConfig',
    'RetrievalConfig',
    'QueryRewriterConfig',
    'RerankerConfig',
    
    # Enums  
    'MessageRole',
    'ExecutionType', 
    'ChunkStage',
    'ChunkStatus',
    'VisualTreatment',
    'IconVariant',
    'IconColor',
    'RetryStrategy',
] 