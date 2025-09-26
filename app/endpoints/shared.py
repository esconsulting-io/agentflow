"""
Shared components for agent endpoints.

This module contains common models, utilities, and helper functions
used across all agent endpoint modules.
"""

import time
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator

# Import framework components
from framework.agents.agent import Agent
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import (
    AgentInfoResponse,
)
from framework.models.enums import SupportedModel
from framework.models.executable import Event

# Import centralized SSE utilities
from framework.utils.sse import safe_json_serialize

# Import kwargs building utilities
from framework.utils.kwargs_utils import (
    build_capability_overrides,
    build_execution_kwargs,
    extract_client_ids,
)

# Removed sys.path manipulation; rely on package-relative imports

logger = get_logger()

# =============================================================================
# PYDANTIC MODELS
# =============================================================================


class ToolInfo(BaseModel):
    """Tool information response model."""

    id: str
    name: str
    description: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    group: str | None = None
    tags: list[str] = Field(default_factory=list)
    icon: str | None = None
    icon_variant: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    requires_approval: bool | None = None
    # Agent context (for agent-scoped tool listings)
    agent_id: str | None = None
    agent_name: str | None = None

    # SubAgentInfo centralized in framework.models.agent_models


class BaseAgentRequest(BaseModel):
    """Clean request model with file attachment support."""

    model_config = {"protected_namespaces": ()}

    message: str
    conversation_id: str  # Required for conversation tracking
    message_id: str  # Required for message tracking
    call_id: str | None = None  # Optional call_id for tracing
    conversation_history: list[dict[str, Any]] | None = None

    # File attachments
    attachment_ids: list[str] | None = None  # List of file IDs from upload

    # Knowledge base integration
    knowledge_base_ids: list[str] | None = None  # List of knowledge base IDs to search

    # REMOVED: tracked_data_point_ids for simplified unified mention system
    # Tracked data points integration removed for cleaner architecture

    # Execution control
    stream: bool = True
    verbose: bool = False

    # LLM overrides
    model_override: str | None = None
    temperature_override: float | None = None
    # New fine-grained generation overrides
    max_tokens_override: int | None = None
    top_p_override: float | None = Field(default=None, ge=0.0, le=1.0)
    frequency_penalty_override: float | None = None
    presence_penalty_override: float | None = None
    max_turns: int | None = None

    # Vision options
    image_detail: str | None = "auto"  # "low", "high", or "auto" for OpenAI vision API

    # Capability overrides
    enable_retrieval: bool | None = None
    enable_planning: bool | None = None
    enable_reasoning: bool | None = None
    enable_reflection: bool | None = None
    max_reflection_attempts: int | None = None

    # Reasoning parameters (for GPT-5, o1, etc.)
    reasoning_effort: str | None = None  # "low", "medium", "high"
    include_reasoning: bool | None = None

    @field_validator("model_override")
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

    @field_validator("image_detail")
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

    arguments: dict[str, Any]
    conversation_id: str  # Required for conversation tracking
    message_id: str  # Required for message tracking
    conversation_history: list[dict[str, Any]] | None = None
    stream: bool = True


class SubAgentCallRequest(BaseAgentRequest):
    """Request model for calling sub-agents directly."""

    additional_context: str = ""
    reset_conversation_history: bool | None = None
    # Note: Inherits all common fields from BaseAgentRequest including stream/verbose
    # Only overrides max_reflection_attempts since sub-agents don't support max_turns
    max_turns: int | None = None  # Not used for sub-agents


class CapabilityRequest(BaseModel):
    """Request model for capability endpoints."""

    query: str
    conversation_history: list[dict[str, Any]] | None = None
    call_id: str | None = None

    # For reflection
    original_query: str | None = None
    response: str | None = None


class ToolRegistrationRequest(BaseModel):
    """Request model for registering tools."""

    name: str
    description: str
    function_code: str  # Python code for the tool function
    parameters: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    group: str | None = None
    # UI/visual metadata
    icon: str | None = None
    icon_color: str | None = None
    require_approval: bool = False
    # Schema/UX
    args_schema: dict[str, Any] | None = None
    param_descriptions: dict[str, str] | None = None
    examples: list[dict[str, Any]] | None = None
    # Security/runtime
    secure_execution: bool = True
    execution_timeout: float | None = None
    # Registration targets
    target_sub_agent_id: str | None = None
    target_agent_ids: list[str] | None = None
    # Optional LLM usage inside the tool
    llm_usage: dict[str, Any] | None = None
    # Optional client credentials toggles/config
    credentials: dict[str, Any] | None = None


class ToolGenerationRequest(BaseModel):
    """Request model to generate tool function code via LLM."""

    model_config = {"protected_namespaces": ()}

    specification: str
    # Optional structured inputs definition from UI
    inputs: list[dict[str, Any]] | None = None  # [{name, type, required, description}]
    output_structure: dict[str, Any] | None = None  # optional JSON schema
    system_prompt: str | None = None
    model_override: str | None = None
    temperature_override: float | None = None
    # Visual/behavior cues
    name: str | None = None
    description: str | None = None
    require_approval: bool = False
    icon: str | None = None
    tags: list[str] | None = None
    group: str | None = None
    # Authoring context
    attachment_ids: list[str] | None = None
    knowledge_base_ids: list[str] | None = None


class ToolDryRunRequest(BaseModel):
    """Request model to dry-run tool code in sandbox with mock/user inputs."""

    function_code: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Optional hints
    args_schema: dict[str, Any] | None = None
    execution_timeout: float | None = None
    # Context
    attachment_ids: list[str] | None = None
    knowledge_base_ids: list[str] | None = None
    # Optional LLM usage in sandbox (Phase 2 for proxying; accepted now for forward-compat)
    llm_usage: dict[str, Any] | None = None


class ToolPersistenceRequest(BaseModel):
    """Request model to persist a tool as a decorated module for auto-discovery."""

    name: str
    description: str
    function_code: str
    tags: list[str] = Field(default_factory=list)
    group: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    require_approval: bool = False
    module_name: str | None = None  # optional preferred filename (without .py)


class SubAgentRegistrationRequest(BaseModel):
    """Request model for registering sub-agents."""

    name: str
    description: str
    icon: str | None = None
    system_prompt: str | None = None
    llm_config: dict[str, Any] | None = None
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
    description: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    group: str | None = None
    tags: list[str] = Field(default_factory=list)
    icon: str | None = None
    icon_variant: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    examples: list[dict[str, Any]] | None = Field(default_factory=list)
    requires_approval: bool | None = None

    # SubAgentInfoResponse centralized in framework.models.agent_models


class AgentConfigResponse(BaseModel):
    """Response model for agent configuration."""

    name: str
    description: str | None
    icon: str | None
    llm_config: dict[str, Any]
    system_prompt: str
    custom_instructions: str | None
    additional_context: dict[str, Any] | None
    examples: list[dict[str, Any]] | None
    max_turns: int
    enable_planning: bool
    enable_reasoning: bool
    enable_reflection: bool
    enable_retrieval: bool
    max_reflection_attempts: int
    planning_config: dict[str, Any] | None
    reasoning_config: dict[str, Any] | None
    reflection_config: dict[str, Any] | None
    retrieval_config: dict[str, Any] | None
    knowledge_bases: list[str] | None
    tool_count: int
    sub_agent_count: int


class AgentConfigUpdate(BaseModel):
    """Request model for updating agent configuration."""

    llm_config: dict[str, Any] | None = None
    system_prompt: str | None = None
    custom_instructions: str | None = None
    additional_context: dict[str, Any] | None = None
    examples: list[dict[str, Any]] | None = None
    max_turns: int | None = None
    enable_planning: bool | None = None
    enable_reasoning: bool | None = None
    enable_reflection: bool | None = None
    enable_retrieval: bool | None = None
    max_reflection_attempts: int | None = None
    planning_config: dict[str, Any] | None = None
    reasoning_config: dict[str, Any] | None = None
    reflection_config: dict[str, Any] | None = None
    retrieval_config: dict[str, Any] | None = None
    knowledge_bases: list[str] | None = None


class SubAgentConfigUpdate(BaseModel):
    """Request model for updating sub-agent configuration."""

    llm_config: dict[str, Any] | None = None
    system_prompt: str | None = None
    custom_instructions: str | None = None
    additional_context: dict[str, Any] | None = None
    examples: list[dict[str, Any]] | None = None
    max_turns: int | None = None
    enable_planning: bool | None = None
    enable_reasoning: bool | None = None
    enable_reflection: bool | None = None
    enable_retrieval: bool | None = None
    max_reflection_attempts: int | None = None
    planning_config: dict[str, Any] | None = None
    reasoning_config: dict[str, Any] | None = None
    reflection_config: dict[str, Any] | None = None
    retrieval_config: dict[str, Any] | None = None
    knowledge_bases: list[str] | None = None


class SubAgentConfigResponse(BaseModel):
    """Response model for subagent configuration."""

    name: str
    description: str | None
    icon: str | None
    llm_config: dict[str, Any]
    system_prompt: str
    custom_instructions: str | None
    additional_context: dict[str, Any] | None
    examples: list[dict[str, Any]] | None
    max_turns: int
    enable_planning: bool
    enable_reasoning: bool
    enable_reflection: bool
    enable_retrieval: bool
    max_reflection_attempts: int
    planning_config: dict[str, Any] | None
    reasoning_config: dict[str, Any] | None
    reflection_config: dict[str, Any] | None
    retrieval_config: dict[str, Any] | None
    knowledge_bases: list[str] | None
    tool_count: int
    sub_agent_count: int


class AgentListResponse(BaseModel):
    agents: list[AgentInfoResponse]


# =============================================================================
# PROMPT CONFIGURATION MODELS
# =============================================================================


class PromptConfigurationRequest(BaseModel):
    """Request model for saving prompt configuration."""

    selected_blocks: list[str]
    include_datetime: bool = True
    include_tools: bool = True
    custom_instructions: str | None = None

    # Enhanced fields for block editing and reordering
    block_overrides: dict[str, dict[str, Any]] | None = None  # Modified block content
    block_order: list[str] | None = None  # Explicit block ordering
    custom_blocks: list[dict[str, Any]] | None = None  # User-created blocks


class PromptConfigurationResponse(BaseModel):
    """Response model for prompt configuration."""

    agent_name: str
    selected_blocks: list[str]
    include_datetime: bool
    include_tools: bool
    custom_instructions: str | None = None
    last_updated: str | None = None

    # Enhanced fields for block editing and reordering
    block_overrides: dict[str, dict[str, Any]] | None = None
    block_order: list[str] | None = None
    custom_blocks: list[dict[str, Any]] | None = None


class SystemPromptPreviewRequest(BaseModel):
    """Request model for previewing the full system prompt."""

    message: str | None = ""
    attachment_ids: list[str] | None = None
    knowledge_base_ids: list[str] | None = None
    custom_instructions: str | None = None
    additional_context: dict[str, Any] | None = None


class SystemPromptPreviewResponse(BaseModel):
    """Response model for the full system prompt."""

    system_prompt: str
    tokens_estimated: int


class PromptBlocksResponse(BaseModel):
    """Response model for listing prompt blocks."""

    blocks: list[dict[str, Any]]  # Will contain PromptBlockMetadata serialized
    agent_defaults: list[str]
    available_categories: list[str]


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

            if hasattr(__main__, "agent_registry"):
                return __main__.agent_registry
        except ImportError:
            pass

        # Try to get from sys.modules
        import sys

        main_module = sys.modules.get("__main__")
        if main_module and hasattr(main_module, "agent_registry"):
            return main_module.agent_registry

        # Try to get from main module if imported
        main_module = sys.modules.get("main")
        if main_module and hasattr(main_module, "agent_registry"):
            return main_module.agent_registry

        # Final fallback - this should not happen in normal operation
        raise ImportError("Could not import agent_registry from main module")


def get_agent_by_id(agent_id: str) -> Agent:
    """Get agent by ID or raise HTTPException."""
    from main import agent_registry

    agent = agent_registry.get_by_id(agent_id)
    if not agent:
        raise HTTPException(
            status_code=404, detail=f"Agent with ID '{agent_id}' not found"
        )
    return agent


async def collect_events_to_json(event_generator):
    """Collect all events from generator and return as JSON."""

    async def collect():
        events = []
        try:
            async for event in event_generator:
                if isinstance(event, Event):
                    events.append(
                        {
                            "type": event.type.value,
                            "call_id": event.call_id,
                            "parent_call_id": event.parent_call_id,
                            "root_call_id": event.root_call_id,
                            "content": safe_json_serialize(event.content),
                            "timestamp": event.timestamp.isoformat(),
                            "metadata": (
                                {
                                    "icon": (
                                        event.metadata.icon if event.metadata else None
                                    ),
                                    "display_name": (
                                        event.metadata.display_name
                                        if event.metadata
                                        else None
                                    ),
                                    "description": (
                                        event.metadata.description
                                        if event.metadata
                                        else None
                                    ),
                                    # Include additional data (e.g., reflection metadata)
                                    **(
                                        event.metadata.additional_data
                                        if hasattr(event.metadata, "additional_data")
                                        else {}
                                    ),
                                }
                                if event.metadata
                                else None
                            ),
                        }
                    )
                else:
                    # Handle non-Event objects with safe serialization
                    events.append({"content": safe_json_serialize(event)})
        except Exception as e:
            logger.error(f"Error collecting events: {e}")
            events.append(
                {
                    "type": "error",
                    "content": {
                        "error_message": str(e),
                        "error_type": type(e).__name__,
                    },
                    "timestamp": time.time(),
                }
            )
        return events

    return await collect()
