"""
Agent Models

Agent configuration models and outcome models for different agent capabilities
like planning, thinking, reflection, and knowledge base integration.
"""

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from config.settings import (
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_ENABLE_PLANNING,
    DEFAULT_ENABLE_REFLECTION,
    DEFAULT_ENABLE_RETRIEVAL,
    DEFAULT_MAX_REFLECTION_ATTEMPTS,
    DEFAULT_MAX_TURNS,
    DEFAULT_PLANNING_LLM_CONFIG,
    DEFAULT_REFLECTION_LLM_CONFIG,
    DEFAULT_RETRIEVAL_LLM_CONFIG,
)

# Import chunking config for knowledge base configuration
from framework.knowledge.chunking import ChunkingConfig

# Import core models
from framework.models.core_models import BaseAgentInfo


class StepStatus(str, Enum):
    """Enumeration of possible step statuses."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class PlanOperation(str, Enum):
    """Enumeration of supported plan update operations."""

    ADD_STEP = "add_step"
    UPDATE_STEP = "update_step"
    REMOVE_STEP = "remove_step"
    COMPLETE_STEP = "complete_step"


class PlanStatus(str, Enum):
    """Enumeration of possible plan statuses."""

    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class QueryRewriterConfig(BaseModel):
    """Configuration for query rewriting."""

    model_config = {"protected_namespaces": ()}

    enabled: bool = False
    model_name: str | None = None
    prompt_template: str | None = None


class RerankerConfig(BaseModel):
    """Configuration for reranking documents."""

    model_config = {"protected_namespaces": ()}

    enabled: bool = False
    model_name: str | None = None
    top_n: int = 5


class PlanningConfig(BaseModel):
    """Configuration for planning capability."""

    llm_config: dict[str, Any] = Field(default_factory=lambda: DEFAULT_PLANNING_LLM_CONFIG.copy())
    prompt_template: str | None = None




class ReflectionConfig(BaseModel):
    """Configuration for reflection capability."""

    llm_config: dict[str, Any] = Field(default_factory=lambda: DEFAULT_REFLECTION_LLM_CONFIG.copy())
    prompt_template: str | None = None
    max_attempts: int = DEFAULT_MAX_REFLECTION_ATTEMPTS


class RetrievalConfig(BaseModel):
    llm_config: dict | None = None
    auto_search: bool = True
    query_rewriter_config: QueryRewriterConfig | None = None
    reranker_config: RerankerConfig | None = None
    top_k: int = 5
    similarity_threshold: float = 0.3
    search_type: Literal["semantic", "hybrid"] = "semantic"
    context_window: int = 0

    def get_llm_config(self, agent_llm_config: dict[str, Any]) -> dict[str, Any]:
        """Return effective LLM config for retrieval features.
        Falls back to retrieval defaults, then agent defaults.
        """
        cfg = (self.llm_config or DEFAULT_RETRIEVAL_LLM_CONFIG).copy()
        if "model" not in cfg and agent_llm_config.get("model"):
            cfg["model"] = agent_llm_config["model"]
        if "temperature" not in cfg and "temperature" in agent_llm_config:
            cfg["temperature"] = agent_llm_config["temperature"]
        return cfg


class KnowledgeConfig(BaseModel):
    """Configuration for knowledge base integration."""

    name: str
    source_type: str = "file"  # file, url, pdf, docx
    source_paths: list[str] = Field(default_factory=list)
    vector_db_type: str = "faiss"  # faiss, chroma
    collection_name: str | None = None
    search_type: str = "hybrid"  # semantic, bm25, hybrid
    similarity_threshold: float = 0.4  # Lower threshold for better recall in development
    context_window: int = 2  # Number of surrounding chunks to include

    # Enhanced chunking configuration
    chunking_config: ChunkingConfig | None = None

    # Direct configuration parameters (used when chunking_config is not provided)
    chunk_size: int = 500  # Size of text chunks for processing
    chunk_overlap: int = 50  # Overlap between chunks
    top_k: int = 10  # Number of top documents to retrieve

    # Optional advanced configs
    reranker_config: RerankerConfig | None = None
    query_rewriter_config: QueryRewriterConfig | None = None

    def get_chunking_config(self) -> ChunkingConfig:
        """Get the chunking configuration, creating a default if none exists."""
        if self.chunking_config:
            return self.chunking_config

        # Create default config from direct parameters
        from framework.knowledge.chunking import get_document_type_config

        base_config = get_document_type_config(self.source_type)

        # Override with configured values
        base_config.chunk_size = self.chunk_size
        base_config.chunk_overlap = self.chunk_overlap

        return base_config


class AgentConfig(BaseAgentInfo):
    """
    Configuration for an agent with optional database persistence support.
    
    This is the single source of truth for agent configuration. All agent
    configuration should flow through this model, whether from:
    - Decorators (@agent, @sub_agent)
    - Database records (AgentFactory)
    - Direct instantiation (Agent(**kwargs))
    """

    # Database fields (optional)
    agent_id: str | None = None  # UUID, optional for creation, required for persistence
    
    # Agent ownership fields
    created_by_user_id: str | None = None  # Auth0 user ID who created this agent
    # implementation_type: 'system' (code-defined, has Python class) or 'user' (UI-created)
    implementation_type: str = 'system'
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_active: bool = True
    metadata: dict[str, Any] | None = None

    # Agent configuration fields
    llm_config: dict[str, Any] = Field(default_factory=lambda: DEFAULT_AGENT_LLM_CONFIG.copy())
    system_prompt: str | None = None
    custom_instructions: str | None = None
    additional_context: dict[str, Any] | None = None
    max_turns: int = DEFAULT_MAX_TURNS
    
    # LLM generation parameters (agent-specific defaults)
    reasoning_effort: str | None = None  # Default reasoning effort for this agent (minimal, low, medium, high)
    max_tokens: int | None = None  # Maximum output tokens for this agent
    top_p: float | None = None  # Nucleus sampling parameter (0.0 to 1.0)
    frequency_penalty: float | None = None  # Repetition penalty (-2.0 to 2.0)
    presence_penalty: float | None = None  # Topic diversity penalty (-2.0 to 2.0)

    # Capability toggles
    enable_planning: bool = DEFAULT_ENABLE_PLANNING
    enable_reflection: bool = DEFAULT_ENABLE_REFLECTION
    enable_retrieval: bool = DEFAULT_ENABLE_RETRIEVAL
    max_reflection_attempts: int = DEFAULT_MAX_REFLECTION_ATTEMPTS

    # Capability configurations - now properly included
    planning_config: PlanningConfig | None = None
    reflection_config: ReflectionConfig | None = None
    retrieval_config: RetrievalConfig | None = None

    # Knowledge base configuration
    knowledge_bases: list[str] | None = None

    # Memory management configuration
    max_conversation_messages: int = 50  # Maximum total messages before pruning
    target_conversation_messages: int = 30  # Target number of messages after pruning
    preserve_recent_turns: int = 10  # Always preserve this many recent complete turns

    # Strict schema enforcement to catch invalid keys at validation time.
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    
    @classmethod
    def merge(
        cls,
        base: "AgentConfig | None" = None,
        override: "AgentConfig | None" = None,
        **kwargs: Any,
    ) -> "AgentConfig":
        """
        Merge multiple configuration sources into a single AgentConfig.
        
        Priority (highest to lowest): kwargs > override > base > defaults
        
        Args:
            base: Base configuration (e.g., from class decorator)
            override: Override configuration (e.g., from constructor arg)
            **kwargs: Additional overrides (e.g., from constructor kwargs)
        
        Returns:
            Merged AgentConfig instance
        """
        # Start with base config values or empty dict
        merged: dict[str, Any] = {}
        
        if base is not None:
            merged.update(base.model_dump(exclude_none=True))
        
        if override is not None:
            for k, v in override.model_dump(exclude_none=True).items():
                if k == "llm_config" and k in merged and isinstance(merged[k], dict) and isinstance(v, dict):
                    merged[k] = {**merged[k], **v}
                else:
                    merged[k] = v
        
        # Apply kwargs overrides (highest priority)
        for k, v in kwargs.items():
            if v is None:
                continue
            if k == "llm_config" and k in merged and isinstance(merged[k], dict) and isinstance(v, dict):
                merged[k] = {**merged[k], **v}
            else:
                merged[k] = v
        
        return cls(**merged)


class DeepResearchOutcome(BaseModel):
    """Model for research tool outcomes."""

    summary: str
    detailed_findings: list[str]
    sources: list[dict[str, Any]]
    citations: list[str]
    confidence_score: float
    iterations_used: int
    search_queries_tried: list[str]
    knowledge_gaps_identified: list[str]
    research_metadata: dict[str, Any]


class RetrievalResult(BaseModel):
    """Model for knowledge base retrieval results."""

    results: list[dict[str, Any]]
    total_results: int
    search_metadata: dict[str, Any]


class ReflectionResult(BaseModel):
    """Model for reflection tool outcomes."""

    adequate: bool
    critique: str


class PlanningResult(BaseModel):
    """Model for planning tool outcomes."""

    plan_steps: list[str] = []
    reasoning: str | None = None
    plan_uuid: str | None = None  # UUID for tracking plan updates


class PlanStep(BaseModel):
    """Individual step within a plan."""

    id: str
    content: str
    status: StepStatus = StepStatus.PENDING
    order: int
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class Plan(BaseModel):
    """Living plan that can be updated over time."""

    uuid: str
    version: int = 1
    status: PlanStatus = PlanStatus.ACTIVE
    steps: list[PlanStep] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    conversation_id: str | None = None
    original_query: str | None = None

    def update_version(self) -> None:
        """Update the version and timestamp."""
        self.updated_at = datetime.now()
        self.version += 1


class PlanUpdate(BaseModel):
    """Update operation for an existing plan."""

    plan_uuid: str
    operation: PlanOperation
    step_id: str | None = None  # For step-specific operations
    step_content: str | None = None  # New content for step operations


class LocationResult(BaseModel):
    """Model for user location detection results."""

    latitude: float
    longitude: float
    city: str | None = None
    region: str | None = None
    country: str | None = None
    country_code: str | None = None
    timezone: str | None = None
    accuracy_meters: float | None = None
    detection_method: str  # "browser_geolocation", "ip_geolocation", "session_storage", "manual"
    formatted_address: str | None = None
    map_url: str | None = None


# === Agent and Tool Info DTOs (centralized) ===
class AgentInfo(BaseModel):
    """Basic information for listing agents."""

    id: str
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    icon_type: str | None = None  # heroicon, custom, provider, emoji, url
    icon_url: str | None = None  # URL to custom SVG if icon_type is custom/provider
    icon_display: str | None = None  # Display value for the icon
    tool_count: int = 0
    sub_agent_count: int = 0
    capabilities: dict[str, bool] = Field(default_factory=dict)


class SubAgentInfo(BaseModel):
    """Basic information for listing sub-agents."""

    id: str
    name: str
    description: str | None = None
    icon: str | None = None
    tool_schema: dict[str, Any] = Field(default_factory=dict)


class AgentInfoResponse(BaseModel):
    """Response DTO mirroring AgentInfo."""

    id: str
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    icon_type: str | None = None  # heroicon, custom, provider, emoji, url
    icon_url: str | None = None  # URL to custom SVG if icon_type is custom/provider
    icon_display: str | None = None  # Display value for the icon
    tool_count: int = 0
    sub_agent_count: int = 0
    capabilities: dict[str, bool] = Field(default_factory=dict)


class SubAgentInfoResponse(BaseModel):
    """Response DTO mirroring SubAgentInfo."""

    id: str
    name: str
    description: str | None = None
    icon: str | None = None
    tool_schema: dict[str, Any] = Field(default_factory=dict)
