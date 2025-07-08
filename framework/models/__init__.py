# Framework Models Package
# 
# This package contains all Pydantic models organized by concern:
# - core_models: Basic request/response/message models
# - stream_models: Streaming chunk definitions
# - agent_models: Agent configuration and outcome models  
# - tool_models: Tool-related models and configurations
# - enums: All enumerations consolidated
# - executable: Executable protocol and event system

# Import everything for backward compatibility
from .core_models import *
# Stream models are commented out - using Event system instead
# from .stream_models import (
#     MessageChunk,
#     create_message_chunk,
#     create_error_chunk,
#     create_execution_context,
#     ExecutionContext,
#     DisplayConfig
# )
from .agent_models import *
from .enums import *
from .executable import (
    Executable,
    Event,
    EventType,
    is_executable,
    get_executable_role
)

# Re-export key classes that are commonly imported
__all__ = [
    # Core Models
    'HistoryMessage',
    'AgentRequest',
    'ToolRequest',
    'ToolResponse',
    'AgentInfoResponse',
    'ToolInfoResponse',
    
    # Stream Models - commented out, using Event system
    # 'MessageChunk',
    # 'create_message_chunk',
    # 'create_error_chunk',
    # 'create_execution_context',
    # 'ExecutionContext',
    # 'DisplayConfig',
    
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
    'ChunkState',
    'ChunkStatus',
    'VisualTreatment',
    'IconVariant',
    'IconColor',
    'RetryStrategy',
    
    # Executable Protocol & Event System
    'Executable',
    'Event',
    'EventType', 
    'is_executable',
    'get_executable_role',
] 