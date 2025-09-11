"""
Agent Models

Agent configuration models and outcome models for different agent capabilities
like planning, thinking, reflection, and knowledge base integration.
"""

from typing import Any, Dict, List, Optional, Literal
from datetime import datetime
from enum import Enum
from pydantic import BaseModel, Field, ConfigDict

from config.settings import (
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_MAX_TURNS,
    DEFAULT_ENABLE_PLANNING,
    DEFAULT_ENABLE_REFLECTION,
    DEFAULT_ENABLE_REASONING,
    DEFAULT_ENABLE_RETRIEVAL,
    DEFAULT_PLANNING_LLM_CONFIG,
    DEFAULT_REASONING_LLM_CONFIG,
    DEFAULT_REFLECTION_LLM_CONFIG,


# === Plan Status Enums ===
class PlanStatus(str, Enum):
    """Enumeration of possible plan statuses."""
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ARCHIVED = "archived"


class StepStatus(str, Enum):
    """Enumeration of possible step statuses."""
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"


class PlanOperation(str, Enum):
    """Enumeration of supported plan update operations."""
    ADD_STEP = "add_step"
    UPDATE_STEP = "update_step"
    REMOVE_STEP = "remove_step"
    COMPLETE_STEP = "complete_step"


class QueryRewriterConfig(BaseModel):
    """Configuration for query rewriting."""
    enabled: bool = False
    model_name: Optional[str] = None
    prompt_template: Optional[str] = None


class RerankerConfig(BaseModel):
    """Configuration for reranking documents."""
    enabled: bool = False
    model_name: Optional[str] = None
    top_n: int = 5


class PlanningConfig(BaseModel):
    """Configuration for planning capability."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_PLANNING_LLM_CONFIG.copy())
    prompt_template: Optional[str] = None
    max_thought_steps: Optional[int] = None


class ReasoningConfig(BaseModel):
    """Configuration for reasoning capability."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_REASONING_LLM_CONFIG.copy())
    prompt_template: Optional[str] = None


class ReflectionConfig(BaseModel):
    """Configuration for reflection capability."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_REFLECTION_LLM_CONFIG.copy())
    prompt_template: Optional[str] = None
    max_attempts: int = DEFAULT_MAX_REFLECTION_ATTEMPTS


class RetrievalConfig(BaseModel):
    llm_config: Optional[dict] = None
    auto_search: bool = True
    query_rewriter_config: Optional[QueryRewriterConfig] = None
    reranker_config: Optional[RerankerConfig] = None
    top_k: int = 5
    similarity_threshold: float = 0.3
    search_type: Literal["semantic", "hybrid"] = "semantic"
    context_window: int = 0

    def get_llm_config(self, agent_llm_config: Dict[str, Any]) -> Dict[str, Any]:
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
    source_paths: List[str] = Field(default_factory=list)
    vector_db_type: str = "faiss"  # faiss, chroma
    collection_name: Optional[str] = None
    search_type: str = "hybrid"  # semantic, bm25, hybrid
    similarity_threshold: float = 0.4  # Lower threshold for better recall in development
    context_window: int = 2  # Number of surrounding chunks to include
    
    # Enhanced chunking configuration
    chunking_config: Optional[ChunkingConfig] = None
    
    # Legacy parameters (for backward compatibility)
    chunk_size: int = 500  # Size of text chunks for processing
    chunk_overlap: int = 50  # Overlap between chunks
    top_k: int = 10  # Number of top documents to retrieve
    
    # Optional advanced configs
    reranker_config: Optional[RerankerConfig] = None
    query_rewriter_config: Optional[QueryRewriterConfig] = None

    def get_chunking_config(self) -> ChunkingConfig:
        """Get the chunking configuration, creating a default if none exists."""
        if self.chunking_config:
            return self.chunking_config
        
        # Create default config from legacy parameters
        from framework.knowledge.chunking import get_document_type_config
        base_config = get_document_type_config(self.source_type)
        
        # Override with legacy values for backward compatibility
        base_config.chunk_size = self.chunk_size
        base_config.chunk_overlap = self.chunk_overlap
        
        return base_config
 

class AgentConfig(BaseAgentInfo):
    """Configuration for an agent."""
    llm_config: Dict[str, Any] = Field(default_factory=lambda: DEFAULT_AGENT_LLM_CONFIG.copy())
    system_prompt: Optional[str] = None
    custom_instructions: Optional[str] = None
    additional_context: Optional[Dict[str, Any]] = None
    examples: Optional[List[Dict[str, Any]]] = None
    max_turns: int = DEFAULT_MAX_TURNS
    
    # Capability toggles
    enable_planning: bool = DEFAULT_ENABLE_PLANNING
    enable_reasoning: bool = DEFAULT_ENABLE_REASONING
    enable_reflection: bool = DEFAULT_ENABLE_REFLECTION
    enable_retrieval: bool = DEFAULT_ENABLE_RETRIEVAL
    max_reflection_attempts: int = DEFAULT_MAX_REFLECTION_ATTEMPTS
    
    # Capability configurations - now properly included
    planning_config: Optional[PlanningConfig] = None
    reasoning_config: Optional[ReasoningConfig] = None
    reflection_config: Optional[ReflectionConfig] = None
    retrieval_config: Optional[RetrievalConfig] = None
    
    # Knowledge base configuration
    knowledge_bases: Optional[List[str]] = None
    
    # Memory management configuration
    max_conversation_messages: int = 50  # Maximum total messages before pruning
    target_conversation_messages: int = 30  # Target number of messages after pruning
    preserve_recent_turns: int = 10  # Always preserve this many recent complete turns

    model_config = ConfigDict(extra="allow")


class DeepResearchOutcome(BaseModel):
    """Model for research tool outcomes."""
    summary: str
    detailed_findings: List[str]
    sources: List[Dict[str, Any]]
    citations: List[str]
    confidence_score: float
    iterations_used: int
    search_queries_tried: List[str]
    knowledge_gaps_identified: List[str]
    research_metadata: Dict[str, Any]


class RetrievalResult(BaseModel):
    """Model for knowledge base retrieval results."""
    results: List[Dict[str, Any]]
    total_results: int
    search_metadata: Dict[str, Any]


class ReflectionResult(BaseModel):
    """Model for reflection tool outcomes."""
    adequate: bool
    critique: str
    
    
class PlanningResult(BaseModel):
    """Model for planning tool outcomes."""
    requires_plan: bool
    plan_steps: Optional[List[str]] = None
    reasoning: Optional[str] = None
    plan_uuid: Optional[str] = None  # UUID for tracking plan updates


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
    steps: List[PlanStep] = Field(default_factory=list)
    status: PlanStatus = PlanStatus.ACTIVE
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    conversation_id: Optional[str] = None
    original_query: Optional[str] = None

    def calculate_progress(self) -> float:
        """Calculate plan completion percentage."""
        if not self.steps:
            return 100.0 if self.status == PlanStatus.COMPLETED else 0.0

        completed_steps = sum(1 for step in self.steps if step.status == StepStatus.COMPLETED)
        return (completed_steps / len(self.steps)) * 100.0

    def update_progress(self) -> None:
        """Update the progress percentage and version."""
        self.updated_at = datetime.now()
        self.version += 1


class PlanUpdate(BaseModel):
    """Update operation for an existing plan."""
    plan_uuid: str
    operation: PlanOperation
    step_id: Optional[str] = None  # For step-specific operations
    step_content: Optional[str] = None  # New content for step operations


class LocationResult(BaseModel):
    """Model for user location detection results."""
    latitude: float
    longitude: float
    city: Optional[str] = None
    region: Optional[str] = None
    country: Optional[str] = None
    country_code: Optional[str] = None
    timezone: Optional[str] = None
    accuracy_meters: Optional[float] = None
    detection_method: str  # "browser_geolocation", "ip_geolocation", "session_storage", "manual"
    formatted_address: Optional[str] = None
    map_url: Optional[str] = None


# === Agent and Tool Info DTOs (centralized) ===
class AgentInfo(BaseModel):
    """Basic information for listing agents."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_count: int = 0
    sub_agent_count: int = 0
    capabilities: Dict[str, bool] = Field(default_factory=dict)


class SubAgentInfo(BaseModel):
    """Basic information for listing sub-agents."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_schema: Dict[str, Any] = Field(default_factory=dict)


class AgentInfoResponse(BaseModel):
    """Response DTO mirroring AgentInfo."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_count: int = 0
    sub_agent_count: int = 0
    capabilities: Dict[str, bool] = Field(default_factory=dict)


class SubAgentInfoResponse(BaseModel):
    """Response DTO mirroring SubAgentInfo."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_schema: Dict[str, Any] = Field(default_factory=dict)