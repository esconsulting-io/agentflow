# Framework package initialization

# from .agents.base_agent import BaseAgent  # Temporarily disabled - using new Agent class
from .agents.agent import Agent
from .tools.base_tool import BaseTool
from .tools.tool import Tool
# from .knowledge.knowledge_base import KnowledgeBase  # Temporarily disabled for import cleanup
from .llm.llm_service import LLMService

from .tools.tool_manager import ToolManager

# Import decorators
from .decorators import agent, register_agent, tool

# Import streaming utilities
from .streaming.progress import progress

# Import model classes
from .models.core_models import ToolRequest, ToolResponse
from .models.enums import ExecutionType, ChunkStage, ChunkState, ChunkStatus
from .models.stream_models import MessageChunk

# Define what gets imported with `from framework import *`
__all__ = [
    # Core classes
    # 'BaseAgent',  # Temporarily disabled - using new Agent class
    'Agent',
    'Tool',
    'KnowledgeBase',
    'LLMService',
    'BaseTool',
    'ToolManager',
    
    # Decorators
    'agent',
    'register_agent',
    'tool',
    
    # Streaming utilities
    'progress',
    
    # Models
    'ToolRequest',
    'ToolResponse',
    'MessageChunk',
    
    # Enums
    'ExecutionType',
    'ChunkStage',
    'ChunkState',
    'ChunkStatus',
]