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
import time

from fastapi import HTTPException, Path
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

# Import framework components
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.models.executable import Event, EventType, EventMetadata
from framework.models.agent_models import (
    AgentInfo,
    AgentInfoResponse,
    SubAgentInfo,
    SubAgentInfoResponse,
)
from framework.models.enums import ExecutionType, SupportedModel
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.utils.kwargs_utils import extract_client_ids, build_execution_kwargs, build_capability_overrides

# Import centralized SSE utilities
from framework.utils.sse import create_sse_response, safe_json_serialize

# Removed sys.path manipulation; rely on package-relative imports

logger = get_logger()

# =============================================================================
# PYDANTIC MODELS
# =============================================================================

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
    animation_type: Optional[str] = None
    requires_approval: Optional[bool] = None
    # Agent context (for agent-scoped tool listings)
    agent_id: Optional[str] = None
    agent_name: Optional[str] = None

    # SubAgentInfo centralized in framework.models.agent_models

class BaseAgentRequest(BaseModel):
    """Clean request model with file attachment support."""
    message: str
    conversation_id: str  # Required for conversation tracking
    message_id: str       # Required for message tracking
    call_id: Optional[str] = None # Optional call_id for tracing
    conversation_history: Optional[List[Dict[str, Any]]] = None
    
    # File attachments
    attachment_ids: Optional[List[str]] = None  # List of file IDs from upload
    
    # Knowledge base integration
    knowledge_base_ids: Optional[List[str]] = None  # List of knowledge base IDs to search
    
    # REMOVED: tracked_data_point_ids for simplified unified mention system
    # Tracked data points integration removed for cleaner architecture
    
    # Execution control
    stream: bool = True
    verbose: bool = False
    
    # LLM overrides
    model_override: Optional[str] = None
    temperature_override: Optional[float] = None
    # New fine-grained generation overrides
    max_tokens_override: Optional[int] = None
    top_p_override: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    frequency_penalty_override: Optional[float] = None
    presence_penalty_override: Optional[float] = None
    max_turns: Optional[int] = None
    
    # Vision options
    image_detail: Optional[str] = "auto"  # "low", "high", or "auto" for OpenAI vision API
    
    # Capability overrides
    enable_retrieval: Optional[bool] = None
    enable_planning: Optional[bool] = None
    enable_reasoning: Optional[bool] = None
    enable_reflection: Optional[bool] = None
    max_reflection_attempts: Optional[int] = None
    
    @field_validator('model_override')
    @classmethod
    def validate_model_override(cls, v):
        """Validate that model_override is a supported model."""
        if v is not None and not SupportedModel.is_valid(v):
            supported_models = SupportedModel.get_supported_models()
            raise ValueError(
                f"Unsupported model '{v}'. "
                f"Supported models are: {', '.join(supported_models)}"
            )
        return v
    
    @field_validator('image_detail')
    @classmethod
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
    reset_conversation_history: Optional[bool] = None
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
    # UI/visual metadata
    icon: Optional[str] = None
    icon_color: Optional[str] = None
    require_approval: bool = False
    # Schema/UX
    args_schema: Optional[Dict[str, Any]] = None
    param_descriptions: Optional[Dict[str, str]] = None
    examples: Optional[List[Dict[str, Any]]] = None
    # Security/runtime
    secure_execution: bool = True
    execution_timeout: Optional[float] = None
    # Registration targets
    target_sub_agent_id: Optional[str] = None
    target_agent_ids: Optional[List[str]] = None
    # Optional LLM usage inside the tool
    llm_usage: Optional[Dict[str, Any]] = None
    # Optional client credentials toggles/config
    credentials: Optional[Dict[str, Any]] = None


class ToolGenerationRequest(BaseModel):
    """Request model to generate tool function code via LLM."""
    specification: str
    # Optional structured inputs definition from UI
    inputs: Optional[List[Dict[str, Any]]] = None  # [{name, type, required, description}]
    output_structure: Optional[Dict[str, Any]] = None  # optional JSON schema
    system_prompt: Optional[str] = None
    model_override: Optional[str] = None
    temperature_override: Optional[float] = None
    # Visual/behavior cues
    name: Optional[str] = None
    description: Optional[str] = None
    require_approval: bool = False
    icon: Optional[str] = None
    tags: Optional[List[str]] = None
    group: Optional[str] = None
    # Authoring context
    attachment_ids: Optional[List[str]] = None
    knowledge_base_ids: Optional[List[str]] = None


class ToolDryRunRequest(BaseModel):
    """Request model to dry-run tool code in sandbox with mock/user inputs."""
    function_code: str
    arguments: Dict[str, Any] = Field(default_factory=dict)
    # Optional hints
    args_schema: Optional[Dict[str, Any]] = None
    execution_timeout: Optional[float] = None
    # Context
    attachment_ids: Optional[List[str]] = None
    knowledge_base_ids: Optional[List[str]] = None
    # Optional LLM usage in sandbox (Phase 2 for proxying; accepted now for forward-compat)
    llm_usage: Optional[Dict[str, Any]] = None


class ToolPersistenceRequest(BaseModel):
    """Request model to persist a tool as a decorated module for auto-discovery."""
    name: str
    description: str
    function_code: str
    tags: List[str] = Field(default_factory=list)
    group: Optional[str] = None
    icon: Optional[str] = None
    icon_color: Optional[str] = None
    require_approval: bool = False
    module_name: Optional[str] = None  # optional preferred filename (without .py)

class SubAgentRegistrationRequest(BaseModel):
    """Request model for registering sub-agents."""
    name: str
    description: str
    icon: Optional[str] = None
    system_prompt: Optional[str] = None
    llm_config: Optional[Dict[str, Any]] = None
    enable_retrieval: bool = True
    enable_planning: bool = True
    enable_reasoning: bool = True
    enable_reflection: bool = True

class SubAgentToolRegistrationRequest(BaseModel):
    """Request model for registering existing tools to sub-agents."""
    tool_identifier: str  # Tool ID or name to lookup from master agent

class KnowledgeBaseSearchRequest(BaseModel):
    """Request model for KB search."""
    query: str
    limit: int = 10
    threshold: float = 0.0

# Response Models
    # AgentInfoResponse centralized in framework.models.agent_models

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
    animation_type: Optional[str] = None
    examples: Optional[List[Dict[str, Any]]] = Field(default_factory=list)
    requires_approval: Optional[bool] = None

    # SubAgentInfoResponse centralized in framework.models.agent_models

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

class AgentConfigUpdate(BaseModel):
    """Request model for updating agent configuration."""
    llm_config: Optional[Dict[str, Any]] = None
    system_prompt: Optional[str] = None
    custom_instructions: Optional[str] = None
    additional_context: Optional[Dict[str, Any]] = None
    examples: Optional[List[Dict[str, Any]]] = None
    max_turns: Optional[int] = None
    enable_planning: Optional[bool] = None
    enable_reasoning: Optional[bool] = None
    enable_reflection: Optional[bool] = None
    enable_retrieval: Optional[bool] = None
    max_reflection_attempts: Optional[int] = None
    planning_config: Optional[Dict[str, Any]] = None
    reasoning_config: Optional[Dict[str, Any]] = None
    reflection_config: Optional[Dict[str, Any]] = None
    retrieval_config: Optional[Dict[str, Any]] = None
    knowledge_bases: Optional[List[str]] = None


class SubAgentConfigUpdate(BaseModel):
    """Request model for updating sub-agent configuration."""
    llm_config: Optional[Dict[str, Any]] = None
    system_prompt: Optional[str] = None
    custom_instructions: Optional[str] = None
    additional_context: Optional[Dict[str, Any]] = None
    examples: Optional[List[Dict[str, Any]]] = None
    max_turns: Optional[int] = None
    enable_planning: Optional[bool] = None
    enable_reasoning: Optional[bool] = None
    enable_reflection: Optional[bool] = None
    enable_retrieval: Optional[bool] = None
    max_reflection_attempts: Optional[int] = None
    planning_config: Optional[Dict[str, Any]] = None
    reasoning_config: Optional[Dict[str, Any]] = None
    reflection_config: Optional[Dict[str, Any]] = None
    retrieval_config: Optional[Dict[str, Any]] = None
    knowledge_bases: Optional[List[str]] = None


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
# PROMPT CONFIGURATION MODELS
# =============================================================================

class PromptConfigurationRequest(BaseModel):
    """Request model for saving prompt configuration."""
    selected_blocks: List[str]
    include_datetime: bool = True
    include_tools: bool = True
    custom_instructions: Optional[str] = None
    
    # Enhanced fields for block editing and reordering
    block_overrides: Optional[Dict[str, Dict[str, Any]]] = None  # Modified block content
    block_order: Optional[List[str]] = None  # Explicit block ordering
    custom_blocks: Optional[List[Dict[str, Any]]] = None  # User-created blocks

class PromptConfigurationResponse(BaseModel):
    """Response model for prompt configuration."""
    agent_name: str
    selected_blocks: List[str]
    include_datetime: bool
    include_tools: bool
    custom_instructions: Optional[str] = None
    last_updated: Optional[str] = None
    
    # Enhanced fields for block editing and reordering
    block_overrides: Optional[Dict[str, Dict[str, Any]]] = None
    block_order: Optional[List[str]] = None
    custom_blocks: Optional[List[Dict[str, Any]]] = None


class SystemPromptPreviewRequest(BaseModel):
    """Request model for previewing the full system prompt."""
    message: Optional[str] = ""
    attachment_ids: Optional[List[str]] = None
    knowledge_base_ids: Optional[List[str]] = None
    custom_instructions: Optional[str] = None
    additional_context: Optional[Dict[str, Any]] = None


class SystemPromptPreviewResponse(BaseModel):
    """Response model for the full system prompt."""
    system_prompt: str
    tokens_estimated: int

class PromptBlocksResponse(BaseModel):
    """Response model for listing prompt blocks."""
    blocks: List[Dict[str, Any]]  # Will contain PromptBlockMetadata serialized
    agent_defaults: List[str]
    available_categories: List[str]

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
    from main import agent_registry
    agent = agent_registry.get_by_id(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
    return agent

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
                            # Include additional data (e.g., reflection metadata)
                            **(event.metadata.additional_data if hasattr(event.metadata, 'additional_data') else {}),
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
                "timestamp": time.time()
            })
        return events
    
    return await collect() 