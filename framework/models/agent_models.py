"""
Agent Models

Agent configuration models and outcome models for agent capabilities like
knowledge base integration.
"""

from datetime import datetime
from enum import Enum
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictBool, field_validator, model_validator

from config.agent_execution import DEFAULT_MAX_TURNS
from config.agent_identity import MAIN_AGENT_NAME, is_main_agent_name
from framework.knowledge.retrieval_mode import DEFAULT_RETRIEVAL_MODE, RetrievalMode
from framework.llm.llm_config import build_llm_config
from framework.models.core_models import BaseAgentInfo
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
from framework.models.prompt_chips import PROMPT_CHIP_MAX_ITEMS, PromptChip
from framework.personalization import (
    DEFAULT_STYLE,
    DEFAULT_VERBOSITY,
    DEFAULT_VOICE,
    normalize_style,
    normalize_verbosity,
    normalize_voice,
)

AGENT_TOOL_COUNT_DESCRIPTION = (
    "Number of active direct agent_tools assignments that are visible in the client catalog; "
    "excludes policy-hidden tools, flag-only capabilities and related sub-agents."
)

TENANT_CONFIGURABLE_LLM_METADATA_KEY = "tenant_configurable_llm"
SYSTEM_AGENT_OVERRIDDEN_FIELDS = "system_agent_overridden_fields"
SYSTEM_AGENT_EDITABLE_METADATA = frozenset({"label", "require_approval", "icon_color", "animation_type"})
DEFAULT_KEEP_MESSAGES = 5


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


# Who may list and run a code-defined agent: every caller, signed-in users who may author agent resources (never a
# runtime session), or verified agent-resource admins.
AgentAccess = Literal["everyone", "agent_authors", "admins"]


class AgentConfig(BaseAgentInfo):
    """
    Configuration for an agent with optional database persistence support.

    This is the single source of truth for agent configuration. All agent
    configuration should flow through this model, whether from:
    - Decorators (@agent, @sub_agent)
    - Database records (AgentFactory)
    - Direct instantiation (Agent(**kwargs))
    """

    revision: int = Field(default=1, ge=1)

    # Internal decorator label — persisted to ``agents.extra_metadata.label``
    # and used by :func:`framework.utils.display_name.resolve_agent_display_name`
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
    # Workspace availability: an unavailable agent is not chatted with, run, delegated to, or assigned as a
    # sub-agent. MainAgent is always available.
    available: StrictBool = True
    metadata: dict[str, Any] | None = None

    # Agent configuration fields
    # Absent keys are unset: no model means the tenant model waterfall picks one per run.
    llm_config: dict[str, Any] = Field(default_factory=dict)
    _explicit_llm_config_keys: frozenset[str] = PrivateAttr(default_factory=frozenset)
    memory_policy: MemoryPolicy = Field(default_factory=MemoryPolicy)
    retrieval_mode: RetrievalMode = DEFAULT_RETRIEVAL_MODE
    additional_context: dict[str, Any] | None = None
    max_turns: int = DEFAULT_MAX_TURNS
    voice: str = DEFAULT_VOICE
    style: str = DEFAULT_STYLE
    verbosity: str = DEFAULT_VERBOSITY
    prompt_chips: list[PromptChip] | None = Field(default=None, max_length=PROMPT_CHIP_MAX_ITEMS)

    # Code-defined sub-agent opt-in to tenant ownership of its complete model config.
    tenant_configurable_llm: StrictBool = False

    # Knowledge base configuration
    kb_retrieval_options: KBRetrievalOptions = Field(default_factory=KBRetrievalOptions)
    knowledge_bases: list[str] | None = None

    # Code-defined prompt blocks omitted from this agent's seeded defaults.
    exclude_prompt_block_ids: tuple[str, ...] = ()

    # Memory management configuration
    keep_messages: int = DEFAULT_KEEP_MESSAGES  # Recent user messages a compaction handoff carries verbatim

    # Strict schema enforcement to catch invalid keys at validation time.
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    @model_validator(mode="after")
    def require_main_agent_available(self) -> Self:
        if not self.available and is_main_agent_name(self.name):
            raise ValueError(f"{MAIN_AGENT_NAME} is always available")
        return self

    @field_validator("exclude_prompt_block_ids", mode="before")
    @classmethod
    def validate_exclude_prompt_block_ids(cls, value: Any) -> tuple[str, ...]:
        from framework.prompts.configuration import (  # noqa: PLC0415  # LAYER-1: cycle via framework.prompts.configuration
            validate_prompt_block_ids,
        )

        if isinstance(value, tuple):
            value = list(value)
        return tuple(validate_prompt_block_ids(value, field_name="exclude_prompt_block_ids"))

    @field_validator("llm_config", mode="before")
    @classmethod
    def validate_llm_config(cls, value: Any) -> dict[str, Any]:
        # Stored agents must remain readable after catalog capabilities change.
        # Authoring and dispatch enforce model compatibility.
        validated = build_llm_config(value, check_response_format_model=False, check_temperature_model=False)
        if validated.get("top_p") is not None and "model" not in validated:
            raise ValueError("llm_config.top_p requires llm_config.model")
        return validated

    def model_post_init(self, _context: Any) -> None:
        explicitly_set_fields = set(self.model_fields_set)
        if "llm_config" in explicitly_set_fields:
            self._explicit_llm_config_keys = frozenset(self.llm_config)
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
