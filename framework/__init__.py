"""
AgentFlow Framework

This module provides the core framework for building AI agents, tools, and workflows.
"""

# from .agents.base_agent import BaseAgent  # Temporarily disabled - using new Agent class
from .agents.agent import Agent
from .agents.sub_agent import SubAgent
from .tools.tool import Tool
from .tools.tool_manager import ToolManager
from .models.executable import Executable, Event, EventType, ExecutionContext
from .models.enums import ExecutionType
from .llm.llm_service import LLMService
from .services import ServiceRegistry

# Import decorators
from .decorators import agent, register_agent, tool

# Import streaming utilities - commented out for Event system
# from .streaming.progress import progress

# Import model classes
from .models.core_models import ToolRequest, ToolResponse

# Define what gets imported with `from framework import *`
__all__ = [
    # Core classes
    'Executable',
    'Event',
    'EventType', 
    'ExecutionContext',
    'ExecutionType',
    
    # Agent classes
    'Agent',
    'SubAgent',
    # 'BaseAgent',  # Temporarily disabled - using new Agent class
    
    # Tool classes
    'Tool',
    # 'BaseTool',  # Temporarily disabled - using new Tool class
    'ToolManager',
    
    # Services
    'LLMService',
    'ServiceRegistry',
    
    # Decorators
    'agent',
    'register_agent',
    'tool',
    
    # Streaming utilities - commented out for Event system
    # 'progress',
    
    # Models
    'ToolRequest',
    'ToolResponse',
]