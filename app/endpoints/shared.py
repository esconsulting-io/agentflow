"""
Shared components for agent endpoints.

This module contains common models, utilities, and helper functions
used across all agent endpoint modules.
"""

import asyncio
import json
import uuid
from typing import Dict, Any, List, Optional, Union
import inspect

from fastapi import HTTPException, Path
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, validator

# Import framework components
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.models.executable import Event, EventType, EventMetadata
from framework.models.enums import ExecutionType, SupportedModel
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.utils.kwargs_utils import extract_client_ids, build_execution_kwargs, build_capability_overrides

# Import from parent app
import sys
import os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logger = get_logger()

# =============================================================================
# CUSTOM JSON SERIALIZATION
# =============================================================================

def safe_json_serialize(obj):
    """
    Safely serialize objects to JSON, handling problematic types.
    
    Args:
        obj: Object to serialize
        
    Returns:
        JSON-serializable representation of the object
    """
    if obj is None:
        return None
    
    # Handle basic JSON-serializable containers first
    if isinstance(obj, dict):
        return {k: safe_json_serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [safe_json_serialize(item) for item in obj]
    
    # Handle async generators and other async objects
    if inspect.isasyncgen(obj):
        return f"<async_generator: {type(obj).__name__}>"
    elif inspect.iscoroutine(obj):
        return f"<coroutine: {type(obj).__name__}>"
    elif inspect.isgenerator(obj):
        return f"<generator: {type(obj).__name__}>"
    elif callable(obj):
        return f"<callable: {type(obj).__name__}>"
    
    # Handle complex objects
    if hasattr(obj, '__dict__'):
        try:
            # Try to convert to dict
            return {k: safe_json_serialize(v) for k, v in obj.__dict__.items()}
        except:
            return f"<object: {type(obj).__name__}>"
    
    # Handle iterables (but not strings)
    if hasattr(obj, '__iter__') and not isinstance(obj, (str, bytes)):
        try:
            return [safe_json_serialize(item) for item in obj]
        except:
            return f"<iterable: {type(obj).__name__}>"
    
    # Try standard JSON serialization
    try:
        json.dumps(obj)
        return obj
    except (TypeError, ValueError):
        return str(obj)

# =============================================================================
# PYDANTIC MODELS
# =============================================================================

class AgentInfo(BaseModel):
    """Agent information response model."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_count: int = 0
    sub_agent_count: int = 0
    capabilities: Dict[str, bool] = Field(default_factory=dict)

class ToolInfo(BaseModel):
    """Tool information response model."""
    id: str
    name: str
    description: Optional[str] = None
    parameters: Dict[str, Any] = Field(default_factory=dict)
    group: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    icon: Optional[str] = None
    icon_variant: Optional[str] = None
    icon_color: Optional[str] = None

class SubAgentInfo(BaseModel):
    """Sub-agent information response model."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_schema: Dict[str, Any] = Field(default_factory=dict)

class BaseAgentRequest(BaseModel):
    """Clean request model with file attachment support."""
    message: str
    conversation_id: str  # Required for conversation tracking
    message_id: str       # Required for message tracking
    call_id: Optional[str] = None # Optional call_id for tracing
    conversation_history: Optional[List[Dict[str, Any]]] = None
    
    # File attachments
    attachment_ids: Optional[List[str]] = None  # List of file IDs from upload
    
    # Execution control
    stream: bool = True
    verbose: bool = False
    
    # LLM overrides
    model_override: Optional[str] = None
    temperature_override: Optional[float] = None
    max_turns: Optional[int] = None
    
    # Vision options
    image_detail: Optional[str] = "auto"  # "low", "high", or "auto" for OpenAI vision API
    
    # Capability overrides
    enable_retrieval: Optional[bool] = None
    enable_planning: Optional[bool] = None
    enable_reasoning: Optional[bool] = None
    enable_reflection: Optional[bool] = None
    max_reflection_attempts: Optional[int] = None
    
    @validator('model_override')
    def validate_model_override(cls, v):
        """Validate that model_override is a supported model."""
        if v is not None and not SupportedModel.is_valid(v):
            supported_models = SupportedModel.get_supported_models()
            raise ValueError(
                f"Unsupported model '{v}'. "
                f"Supported models are: {', '.join(supported_models)}"
            )
        return v
    
    @validator('image_detail')
    def validate_image_detail(cls, v):
        """Validate that image_detail is a supported value."""
        if v is not None and v not in ["low", "high", "auto"]:
            raise ValueError(
                f"Unsupported image_detail '{v}'. "
                f"Supported values are: 'low', 'high', 'auto'"
            )
        return v

class ToolCallRequest(BaseModel):
    """Request model for calling tools directly."""
    arguments: Dict[str, Any]
    conversation_id: str  # Required for conversation tracking
    message_id: str       # Required for message tracking
    conversation_history: Optional[List[Dict[str, Any]]] = None
    stream: bool = True

class SubAgentCallRequest(BaseAgentRequest):
    """Request model for calling sub-agents directly."""
    additional_context: str = ""
    # Note: Inherits all common fields from BaseAgentRequest including stream/verbose
    # Only overrides max_reflection_attempts since sub-agents don't support max_turns
    max_turns: Optional[int] = None  # Not used for sub-agents

class CapabilityRequest(BaseModel):
    """Request model for capability endpoints."""
    query: str
    conversation_history: Optional[List[Dict[str, Any]]] = None
    call_id: Optional[str] = None
    
    # For reflection
    original_query: Optional[str] = None
    response: Optional[str] = None

class ToolRegistrationRequest(BaseModel):
    """Request model for registering tools."""
    name: str
    description: str
    function_code: str  # Python code for the tool function
    parameters: Dict[str, Any] = Field(default_factory=dict)
    tags: List[str] = Field(default_factory=list)
    group: Optional[str] = None

class SubAgentRegistrationRequest(BaseModel):
    """Request model for registering sub-agents."""
    name: str
    description: str
    icon: Optional[str] = None
    llm_config: Optional[Dict[str, Any]] = None
    enable_retrieval: bool = True
    enable_planning: bool = True
    enable_reasoning: bool = True
    enable_reflection: bool = True

class KnowledgeBaseSearchRequest(BaseModel):
    """Request model for KB search."""
    query: str
    limit: int = 10
    threshold: float = 0.0

# Response Models
class AgentInfoResponse(BaseModel):
    """Response model for agent information."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_count: int = 0
    sub_agent_count: int = 0
    capabilities: Dict[str, bool] = Field(default_factory=dict)

class ToolInfoResponse(BaseModel):
    """Response model for tool information."""
    id: str
    name: str
    description: Optional[str] = None
    parameters: Dict[str, Any] = Field(default_factory=dict)
    group: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    icon: Optional[str] = None
    icon_variant: Optional[str] = None
    icon_color: Optional[str] = None
    examples: Optional[List[Dict[str, Any]]] = Field(default_factory=list)

class SubAgentInfoResponse(BaseModel):
    """Response model for sub-agent information."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_schema: Dict[str, Any] = Field(default_factory=dict)

class AgentConfigResponse(BaseModel):
    """Response model for agent configuration."""
    name: str
    description: Optional[str]
    icon: Optional[str]
    llm_config: Dict[str, Any]
    system_prompt: str
    custom_instructions: Optional[str]
    additional_context: Optional[Dict[str, Any]]
    examples: Optional[List[Dict[str, Any]]]
    max_turns: int
    enable_planning: bool
    enable_reasoning: bool
    enable_reflection: bool
    enable_retrieval: bool
    max_reflection_attempts: int
    planning_config: Optional[Dict[str, Any]]
    reasoning_config: Optional[Dict[str, Any]]
    reflection_config: Optional[Dict[str, Any]]
    retrieval_config: Optional[Dict[str, Any]]
    knowledge_bases: Optional[List[str]]
    tool_count: int
    sub_agent_count: int

class SubAgentConfigResponse(BaseModel):
    """Response model for subagent configuration."""
    name: str
    description: Optional[str]
    icon: Optional[str]
    llm_config: Dict[str, Any]
    system_prompt: str
    custom_instructions: Optional[str]
    additional_context: Optional[Dict[str, Any]]
    examples: Optional[List[Dict[str, Any]]]
    max_turns: int
    enable_planning: bool
    enable_reasoning: bool
    enable_reflection: bool
    enable_retrieval: bool
    max_reflection_attempts: int
    planning_config: Optional[Dict[str, Any]]
    reasoning_config: Optional[Dict[str, Any]]
    reflection_config: Optional[Dict[str, Any]]
    retrieval_config: Optional[Dict[str, Any]]
    knowledge_bases: Optional[List[str]]
    tool_count: int
    sub_agent_count: int

class AgentListResponse(BaseModel):
    agents: List[AgentInfoResponse]

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

# Global reference to agent registry - will be set by main.py
_agent_registry = None

def set_agent_registry(registry):
    """Set the agent registry reference. Called by main.py during startup."""
    global _agent_registry
    _agent_registry = registry

def get_agent_registry():
    """Get the agent registry."""
    global _agent_registry
    
    if _agent_registry is not None:
        return _agent_registry
    
    # Fallback: Try to import from main module
    try:
        # Try importing from the main module
        import main  # type: ignore
        return main.agent_registry  # type: ignore
    except ImportError:
        try:
            # Try importing from __main__ (when run as script)
            import __main__
            if hasattr(__main__, 'agent_registry'):
                return __main__.agent_registry
        except ImportError:
            pass
        
        # Try to get from sys.modules
        import sys
        main_module = sys.modules.get('__main__')
        if main_module and hasattr(main_module, 'agent_registry'):
            return main_module.agent_registry
        
        # Try to get from main module if imported
        main_module = sys.modules.get('main')
        if main_module and hasattr(main_module, 'agent_registry'):
            return main_module.agent_registry
        
        # Final fallback - this should not happen in normal operation
        raise ImportError("Could not import agent_registry from main module")

def get_agent_by_id(agent_id: str) -> Agent:
    """Get agent by ID or raise HTTPException."""
    registry = get_agent_registry()
    agent = registry.get_by_id(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
    return agent

def create_event_stream_response(event_generator):
    """Create a streaming response for events."""
    async def event_stream():
        try:
            async for event in event_generator:
                if isinstance(event, Event):
                    # Convert Event to dict for JSON serialization with safe handling
                    event_dict = {
                        "type": event.type.value,
                        "call_id": event.call_id,
                        "parent_call_id": event.parent_call_id,
                        "root_call_id": event.root_call_id,
                        "content": safe_json_serialize(event.content),
                        "timestamp": event.timestamp.isoformat(),
                        "metadata": {
                            "icon": event.metadata.icon if event.metadata else None,
                            "display_name": event.metadata.display_name if event.metadata else None,
                            "description": event.metadata.description if event.metadata else None,
                        } if event.metadata else None
                    }
                    yield f"data: {json.dumps(event_dict)}\n\n"
                else:
                    # Handle non-Event objects with safe serialization
                    safe_event = safe_json_serialize(event)
                    yield f"data: {json.dumps(safe_event)}\n\n"
        except Exception as e:
            logger.error(f"Error in event stream: {e}")
            error_event = {
                "type": "error",
                "content": {"error_message": str(e), "error_type": type(e).__name__},
                "timestamp": "2024-01-01T00:00:00Z"
            }
            yield f"data: {json.dumps(error_event)}\n\n"
    
    return StreamingResponse(event_stream(), media_type="text/plain")

async def collect_events_to_json(event_generator):
    """Collect all events from generator and return as JSON."""
    async def collect():
        events = []
        try:
            async for event in event_generator:
                if isinstance(event, Event):
                    events.append({
                        "type": event.type.value,
                        "call_id": event.call_id,
                        "parent_call_id": event.parent_call_id,
                        "root_call_id": event.root_call_id,
                        "content": safe_json_serialize(event.content),
                        "timestamp": event.timestamp.isoformat(),
                        "metadata": {
                            "icon": event.metadata.icon if event.metadata else None,
                            "display_name": event.metadata.display_name if event.metadata else None,
                            "description": event.metadata.description if event.metadata else None,
                        } if event.metadata else None
                    })
                else:
                    # Handle non-Event objects with safe serialization
                    events.append({"content": safe_json_serialize(event)})
        except Exception as e:
            logger.error(f"Error collecting events: {e}")
            events.append({
                "type": "error",
                "content": {"error_message": str(e), "error_type": type(e).__name__},
                "timestamp": "2024-01-01T00:00:00Z"
            })
        return events
    
    return await collect() 