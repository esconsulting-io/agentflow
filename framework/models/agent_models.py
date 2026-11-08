"""
Agent Models

Agent configuration models and outcome models for agent capabilities like
reflection and knowledge base integration.
"""

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal, Self, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictBool, field_validator, model_validator

from config.settings import (
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_ENABLE_REFLECTION,
    DEFAULT_MAX_REFLECTION_ATTEMPTS,
    DEFAULT_MAX_TURNS,
    REFLECTION_ATTEMPTS_CEILING,
    REFLECTION_CRITERIA_MAX_CHARS,
)
from framework.knowledge.retrieval_mode import RetrievalMode
from framework.llm.model_registry import (
    ImageGenerationModelId,
    JsonSchemaModelId,
    build_llm_config,
    validate_top_p_capability,
)
from framework.models.core_models import BaseAgentInfo
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
from framework.models.prompt_chips import PROMPT_CHIP_MAX_ITEMS, PromptChip, PromptChipSource
from framework.personalization import (
    DEFAULT_STYLE,
    DEFAULT_VERBOSITY,
    DEFAULT_VOICE,
    normalize_style,
    normalize_verbosity,
    normalize_voice,
)

ReflectionAttemptCount: TypeAlias = Annotated[
    int,
    Field(ge=0, le=REFLECTION_ATTEMPTS_CEILING),
]

# Free-text rubric addendum appended to the reflection judge instructions. An
# empty string means "no additional criteria"; over-length input is rejected at
# the mutation boundary rather than truncated.
ReflectionCriteria: TypeAlias = Annotated[
    str,
    Field(max_length=REFLECTION_CRITERIA_MAX_CHARS),
]

AGENT_TOOL_COUNT_DESCRIPTION = (
    "Number of active direct agent_tools assignments that are visible in the client catalog; "
    "excludes policy-hidden tools, flag-only capabilities and related sub-agents."
)

TENANT_CONFIGURABLE_LLM_METADATA_KEY = "tenant_configurable_llm"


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
    MOVE_STEP = "move_step"
    COMPLETE_STEP = "complete_step"
    START_STEP = "start_step"
    SET_STATUS = "set_status"


class PlanStatus(str, Enum):
    """Enumeration of possible plan statuses."""

    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class AgentConfig(BaseAgentInfo):
    """
    Configuration for an agent with optional database persistence support.

    This is the single source of truth for agent configuration. All agent
    configuration should flow through this model, whether from:
    - Decorators (@agent, @sub_agent)
    - Database records (AgentFactory)
    - Direct instantiation (Agent(**kwargs))
    """

    # Internal decorator label — persisted to ``agents.extra_metadata.label``
    # and used by :func:`framework.agents.display_name.resolve_agent_display_name`
    # as the second-priority fallback after the per-tenant override. Not
    # exposed in API responses; clients see only ``display_name``.
    label: str | None = None

    # Database fields (optional)
    id: str | None = None  # UUID, optional for creation, required for persistence

    # Agent ownership fields
    created_by_user_id: str | None = None  # Auth0 user ID who created this agent
    # System agents are code-defined and have registered Python implementations.
    # Non-system agents are UI/API-created and loaded from DB configuration.
    is_system_agent: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_active: bool = True
    metadata: dict[str, Any] | None = None

    # Agent configuration fields
    llm_config: dict[str, Any] = Field(default_factory=lambda: DEFAULT_AGENT_LLM_CONFIG.copy())
    _explicit_llm_config_keys: frozenset[str] = PrivateAttr(default_factory=frozenset)
    memory_policy: MemoryPolicy = Field(default_factory=MemoryPolicy)
    retrieval_mode: RetrievalMode = "both"
    additional_context: dict[str, Any] | None = None
    max_turns: int = DEFAULT_MAX_TURNS
    voice: str = DEFAULT_VOICE
    style: str = DEFAULT_STYLE
    verbosity: str = DEFAULT_VERBOSITY
    prompt_chips: list[PromptChip] | None = Field(default=None, max_length=PROMPT_CHIP_MAX_ITEMS)

    # Capability toggles
    enable_reflection: bool = DEFAULT_ENABLE_REFLECTION
    max_reflection_attempts: ReflectionAttemptCount = DEFAULT_MAX_REFLECTION_ATTEMPTS
    # ``None`` (the default) inherits the tenant/global reflection judge model;
    # a concrete id pins this agent's judge (validated schema-capable).
    reflection_model: JsonSchemaModelId | None = None
    image_generation_model: ImageGenerationModelId | None = None
    # Per-agent addendum appended to the reflection judge rubric. ``None`` (or an
    # empty string) leaves the platform rubric byte-identical.
    reflection_criteria: ReflectionCriteria | None = None

    # Code-defined sub-agent opt-in to tenant ownership of its complete model config.
    tenant_configurable_llm: StrictBool = False

    # Knowledge base configuration
    kb_retrieval_options: KBRetrievalOptions = Field(default_factory=KBRetrievalOptions)
    knowledge_bases: list[str] | None = None

    # Code-defined prompt blocks omitted from this agent's seeded defaults.
    exclude_prompt_block_ids: tuple[str, ...] = ()

    # Memory management configuration
    keep_messages: int = 5  # Recent-tail size kept after compaction

    # Strict schema enforcement to catch invalid keys at validation time.
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    @field_validator("exclude_prompt_block_ids", mode="before")
    @classmethod
    def validate_exclude_prompt_block_ids(cls, value: Any) -> tuple[str, ...]:
        from framework.prompts.configuration import validate_prompt_block_ids

        if isinstance(value, tuple):
            value = list(value)
        return tuple(validate_prompt_block_ids(value, field_name="exclude_prompt_block_ids"))

    @field_validator("llm_config", mode="before")
    @classmethod
    def validate_llm_config(cls, value: Any) -> dict[str, Any]:
        # Stored agents must remain readable after catalog capabilities change.
        # Authoring and dispatch enforce model compatibility.
        validated = build_llm_config(value, check_response_format_model=False)
        if validated.get("top_p") is not None and "model" not in validated:
            validate_top_p_capability(DEFAULT_AGENT_LLM_CONFIG.get("model"), field_name="llm_config")
        return validated

    def model_post_init(self, _context: Any) -> None:
        explicitly_set_fields = set(self.model_fields_set)
        if "llm_config" in explicitly_set_fields:
            self._explicit_llm_config_keys = frozenset(self.llm_config)
        self.llm_config = {**DEFAULT_AGENT_LLM_CONFIG, **self.llm_config}
        self.voice = normalize_voice(self.voice)
        self.style = normalize_style(self.style)
        self.verbosity = normalize_verbosity(self.verbosity)
        self.__pydantic_fields_set__ = explicitly_set_fields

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
            for k, v in override.model_dump(exclude_none=True, exclude_unset=True).items():
                if k == "llm_config" and isinstance(v, dict):
                    v = {key: v[key] for key in override._explicit_llm_config_keys if key in v}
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


class RetrievalResult(BaseModel):
    """Model for knowledge base retrieval results."""

    results: list[dict[str, Any]]
    total_results: int
    search_metadata: dict[str, Any]


class ReflectionResult(BaseModel):
    """Model for reflection tool outcomes."""

    outcome: Literal["passed", "failed", "errored"]
    critique: str

    @model_validator(mode="after")
    def validate_critique(self) -> Self:
        has_critique = bool(self.critique.strip())
        if self.outcome == "failed" and not has_critique:
            raise ValueError("A failed reflection outcome requires a critique")
        if self.outcome != "failed" and has_critique:
            raise ValueError(f"A {self.outcome} reflection outcome cannot include a critique")
        return self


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
    detection_method: str  # "browser_geolocation" or "manual"
    formatted_address: str | None = None
    map_url: str | None = None


class AgentInfo(BaseModel):
    """Basic information for listing agents.

    ``display_name`` is server-resolved (tenant override → decorator
    label → humanized class name) and is the only label clients should
    render. See :mod:`framework.agents.display_name`.
    """

    id: str
    name: str
    display_name: str
    retrieval_mode: RetrievalMode = "both"
    description: str | None = None
    icon: str | None = None
    icon_type: str | None = None
    icon_url: str | None = None
    icon_display: str | None = None
    icon_color: str | None = None
    tool_count: int = Field(description=AGENT_TOOL_COUNT_DESCRIPTION)
    sub_agent_count: int = 0
    capabilities: dict[str, bool] = Field(default_factory=dict)
    prompt_chips: list[PromptChip]
    prompt_chips_source: PromptChipSource
    default_prompt_chips: list[PromptChip]
