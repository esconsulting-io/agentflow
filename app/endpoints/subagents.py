# pyright: reportArgumentType=false
"""
Sub-Agent Management Endpoints

Provides CRUD operations for dynamic sub-agents.
System sub-agent configuration is code-managed; tenant-owned parent and
resource assignments, reflection settings, and the approval requirement
remain editable.
"""

import asyncio
from datetime import datetime
from typing import Annotated, Any, Self, cast
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationInfo, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.endpoints.catalog_exposure import (
    exposed_artifact_assignment_ids,
    exposed_artifact_assignment_ids_by_agent,
    exposed_tool_assignment_ids,
)
from app.endpoints.knowledge_bases.helpers import (
    knowledge_base_assignment_authorizer,
    visible_knowledge_base_ids,
)
from app.endpoints.management import _materialize_tool_catalog, _read_tool_catalogs
from app.endpoints.principal_guards import is_tenant_admin_principal, require_tenant_admin_principal
from app.endpoints.shared import (
    PromptBlockCreateMutation,
    ResourceAvailabilityUpdate,
    config_to_dict,
    get_agent_by_id,
    get_agent_registry,
    invalidate_runtime_caches_after_commit,
    require_sub_agent,
    validate_resource_uuid_ids,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from config.settings import (
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_MAX_REFLECTION_ATTEMPTS,
)
from framework.agent_request_options import (
    AGENT_REQUEST_ID_LIST_MAX_ITEMS,
    AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
    validate_exact_non_empty_string,
    validate_optional_id_list,
)
from framework.agents.access import agent_is_accessible
from framework.agents.agent_factory import AgentFactory
from framework.agents.display_name import resolve_agent_display_name
from framework.agents.identity import is_main_agent
from framework.database.connection import get_database
from framework.extensions.catalog_exposure import is_tool_exposed_in_catalog
from framework.knowledge.retrieval_mode import RetrievalMode
from framework.llm.model_registry import (
    ImageGenerationModelId,
    JsonSchemaModelId,
    ReasoningNotSupportedError,
    build_llm_config,
    validate_llm_config_update,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import (
    AGENT_TOOL_COUNT_DESCRIPTION,
    AgentConfig,
    ReflectionAttemptCount,
    ReflectionCriteria,
)
from framework.models.enums import ExecutionType
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
from framework.models.prompt_chips import (
    DEFAULT_PROMPT_CHIPS,
    PROMPT_CHIP_MAX_ITEMS,
    PromptChip,
    PromptChipSource,
    effective_prompt_chips,
    prompt_chip_source,
)
from framework.personalization import DEFAULT_SUB_AGENT_VERBOSITY, validate_style, validate_verbosity, validate_voice
from framework.prompts.configuration import validate_prompt_block_ids
from framework.registry import tool_registry
from framework.services.agent_catalog_service import get_active_agent_config, visible_parent_agent_ids
from framework.services.agent_tool_assignment_service import (
    ActiveAgentToolAssignments,
    get_active_agent_tool_assignments,
    require_active_agent_tool_assignments,
)
from framework.services.agent_tool_requirements import RequiredToolError
from framework.services.knowledge_base_assignments import runtime_visible_knowledge_base_ids
from framework.services.subagent_service import (
    InvalidPromptCompositionError,
    InvalidToolAssignmentsError,
    SubAgentService,
)
from framework.services.tenant_config_service import (
    get_agent_display_name_override,
    get_agent_display_name_overrides,
)
from framework.tools.tool import Tool
from framework.utils.db_session import session_scope
from framework.utils.icon_resolver import get_icon_metadata

logger = get_logger()


class _Sentinel:
    """Marker for "no tenant_override supplied" so callers can pass ``None``
    meaning "no override exists, use decorator label" while leaving the
    parameter unset to trigger an automatic lookup."""


_UNSET = _Sentinel()

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent/{id}/subagents",
    tags=["Sub-Agents"],
)


def _agent_timestamp(value: datetime | None, field_name: str) -> str:
    if value is None:
        raise ValueError(f"AgentConfig.{field_name} is required for sub-agent responses")
    return value.isoformat()


async def _invalidate_subagent_runtime_caches(*agent_ids: str) -> None:
    await invalidate_runtime_caches_after_commit(
        *agent_ids,
        tools=True,
        operation="sub-agent mutation",
        tool_state=tool_registry,
        registry_factory=get_agent_registry,
    )


def _requires_delegation_approval(agent: AgentConfig) -> bool:
    """Report the approval flag dispatch enforces for this sub-agent.

    Resolved through ``AgentFactory.sub_agent_approval_config`` — the same call
    that puts the value on the runtime instance — so the panel cannot disagree
    with what a delegation actually does.
    """
    try:
        approval_config = AgentFactory.sub_agent_approval_config(agent)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Invalid approval configuration for sub-agent '{agent.id}': {e}",
        ) from e
    return approval_config is not None and approval_config.enabled


def _validate_assignment_list(
    value: list[str] | None,
    field_name: str,
    *,
    max_items: int = AGENT_REQUEST_ID_LIST_MAX_ITEMS,
) -> list[str] | None:
    if value is None:
        raise ValueError(f"'{field_name}' cannot be null; omit it or send a list")
    validated = validate_optional_id_list(value, field_name, max_items=max_items)
    if validated is not None and len(validated) != len(set(validated)):
        raise ValueError(f"'{field_name}' cannot contain duplicate values")
    return validated


class _SubAgentAssignments(BaseModel):
    """Exact assignment contract shared by create and update."""

    model_config = ConfigDict(extra="forbid")

    tool_ids: list[str] | SkipJsonSchema[None] = Field(
        ..., description="Exact optional tool selections; required capability tools are attached automatically"
    )
    kb_ids: list[str] | SkipJsonSchema[None] = Field(..., description="Exact knowledge base IDs to assign")
    skill_ids: list[str] | SkipJsonSchema[None] = Field(..., description="List of skill IDs to assign")
    artifact_ids: list[str] | SkipJsonSchema[None] = Field(..., description="List of artifact type IDs to assign")
    parent_ids: list[str] | SkipJsonSchema[None] = Field(default=None, description="Exact active parent agent IDs")
    tool_approval_overrides: dict[str, StrictBool] | SkipJsonSchema[None] = Field(
        default=None,
        description="Per-assignment approval overrides keyed by tool ID",
    )

    @model_validator(mode="after")
    def reject_null_assignments(self) -> Self:
        invalid_fields = sorted(
            field_name
            for field_name in self.model_fields_set
            if field_name in _SubAgentAssignments.model_fields and getattr(self, field_name) is None
        )
        if invalid_fields:
            raise ValueError(
                f"Assignment fields cannot be null; omit them or send a value: {', '.join(invalid_fields)}"
            )
        return self

    @field_validator("tool_ids")
    @classmethod
    def validate_tool_ids(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        return validate_resource_uuid_ids(
            value,
            info.field_name,
            max_items=AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
        )

    @field_validator("kb_ids", "skill_ids", "artifact_ids")
    @classmethod
    def validate_resource_assignments(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        return validate_resource_uuid_ids(value, info.field_name)

    @field_validator("parent_ids")
    @classmethod
    def validate_parent_ids(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        validated = _validate_assignment_list(value, info.field_name)
        return validated


class SubAgentCreateRequest(_SubAgentAssignments):
    """Request model for creating a sub-agent."""

    name: str = Field(..., min_length=1, max_length=255, description="Sub-agent name")
    label: str | None = Field(default=None, max_length=255, description="Optional display label")
    description: str = Field(..., min_length=1, description="Sub-agent description")
    enabled: StrictBool = Field(default=True, description="Initial parent relationship availability")
    llm_config: dict[str, Any] | None = Field(default=None, description="LLM configuration")
    memory_policy: MemoryPolicy = Field(default_factory=MemoryPolicy)
    retrieval_mode: RetrievalMode = "both"
    icon: str | None = Field(default="group", description="UI icon name")
    icon_type: str | None = Field(default="heroicon", description="Icon type (heroicon, custom, provider, emoji, url)")
    icon_color: str | None = Field(default=None, description="Icon color (e.g., blue, red, green)")
    animation_type: str | None = Field(default=None, description="Icon animation type")
    kb_retrieval_options: KBRetrievalOptions = Field(default_factory=KBRetrievalOptions)
    enable_reflection: StrictBool = Field(default=False, description="Enable reflection capability")
    max_reflection_attempts: ReflectionAttemptCount = DEFAULT_MAX_REFLECTION_ATTEMPTS
    # Omitted/null stores null (inherit the tenant/global judge); a concrete id
    # pins this agent's judge (validated schema-capable).
    reflection_model: JsonSchemaModelId | None = None
    image_generation_model: ImageGenerationModelId | None = None
    reflection_criteria: ReflectionCriteria | None = Field(
        default=None,
        description="Optional per-agent addendum appended to the reflection judge rubric.",
    )
    require_approval: StrictBool = Field(default=False, description="Require approval before dispatch")
    voice: str = Field(default="default", description="Default response voice")
    style: str = Field(default="default", description="Default response structure")
    verbosity: str = Field(default=DEFAULT_SUB_AGENT_VERBOSITY, description="Default response length/detail")
    guardrail_ids: list[str] = Field(
        ...,
        description="Exact guardrail slugs to assign at create; send an empty list to assign none.",
    )
    block_ids: list[str] | None = Field(
        default=None,
        description=(
            "Optional customized prompt-block composition (ordered selection) applied atomically at create. "
            "Omit to snapshot the current tenant defaults."
        ),
    )
    block_mutations: list[PromptBlockCreateMutation] | None = Field(
        default=None,
        description=(
            "Optional new agent-owned prompt blocks created in the same transaction. "
            "Only 'create' mutations are valid at create time; requires block_ids."
        ),
    )
    prompt_chips: list[PromptChip] | None = Field(default=None, max_length=PROMPT_CHIP_MAX_ITEMS)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return cast(str, validate_exact_non_empty_string(value, "name", required=True))

    @field_validator("guardrail_ids")
    @classmethod
    def validate_guardrail_ids_setting(cls, value: list[str]) -> list[str]:
        validated = cast(list[str], validate_optional_id_list(value, "guardrail_ids"))
        if len(validated) != len(set(validated)):
            raise ValueError("'guardrail_ids' cannot contain duplicate values")
        return validated

    @field_validator("block_ids")
    @classmethod
    def validate_block_ids_setting(cls, value: list[str] | None) -> list[str] | None:
        return validate_prompt_block_ids(value, field_name="block_ids") if value is not None else None

    @field_validator("block_mutations")
    @classmethod
    def validate_block_mutations_setting(
        cls, value: list[PromptBlockCreateMutation] | None
    ) -> list[PromptBlockCreateMutation] | None:
        if value is None:
            return None
        block_ids = [mutation.block_id for mutation in value]
        if len(block_ids) != len(set(block_ids)):
            raise ValueError("block_mutations contains duplicate block ids")
        return value

    @model_validator(mode="after")
    def validate_prompt_composition(self) -> "SubAgentCreateRequest":
        if self.block_mutations is not None and self.block_ids is None:
            raise ValueError("block_mutations require block_ids to select the created blocks")
        if self.block_mutations is not None:
            unselected_ids = {mutation.block_id for mutation in self.block_mutations} - set(self.block_ids or [])
            if unselected_ids:
                raise ValueError(f"Created prompt blocks must be selected in block_ids: {sorted(unselected_ids)}")
        if self.llm_config is not None and self.llm_config.get("top_p") is not None:
            build_llm_config(self.llm_config, defaults=DEFAULT_AGENT_LLM_CONFIG)
        return self

    @field_validator("voice")
    @classmethod
    def validate_voice_setting(cls, value: str) -> str:
        return validate_voice(value)

    @field_validator("style")
    @classmethod
    def validate_style_setting(cls, value: str) -> str:
        return validate_style(value)

    @field_validator("verbosity")
    @classmethod
    def validate_verbosity_setting(cls, value: str) -> str:
        return validate_verbosity(value)

    @field_validator("llm_config")
    @classmethod
    def build_llm_config_setting(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return build_llm_config(value) if value is not None else None


class SubAgentUpdateRequest(_SubAgentAssignments):
    """Request model for updating a sub-agent."""

    tool_ids: list[str] | SkipJsonSchema[None] = Field(
        default=None, description="Exact optional tool selections; required capability tools are attached automatically"
    )
    kb_ids: list[str] | SkipJsonSchema[None] = Field(default=None, description="Exact knowledge base IDs to assign")
    skill_ids: list[str] | SkipJsonSchema[None] = Field(default=None, description="List of skill IDs to assign")
    artifact_ids: list[str] | SkipJsonSchema[None] = Field(
        default=None, description="List of artifact type IDs to assign"
    )
    guardrail_ids: list[str] | SkipJsonSchema[None] = Field(
        default=None,
        description="Exact guardrail slugs to assign",
    )
    name: str | SkipJsonSchema[None] = None
    label: Annotated[str, Field(max_length=255)] | SkipJsonSchema[None] = Field(
        default=None,
        description="Optional display label",
    )
    description: str | SkipJsonSchema[None] = None
    llm_config: dict[str, Any] | SkipJsonSchema[None] = None
    memory_policy: MemoryPolicy | SkipJsonSchema[None] = None
    retrieval_mode: RetrievalMode | SkipJsonSchema[None] = None
    icon: str | SkipJsonSchema[None] = None
    icon_type: str | SkipJsonSchema[None] = None
    icon_color: str | SkipJsonSchema[None] = None
    animation_type: str | SkipJsonSchema[None] = None
    kb_retrieval_options: KBRetrievalOptions | SkipJsonSchema[None] = None
    enable_reflection: StrictBool | SkipJsonSchema[None] = None
    max_reflection_attempts: ReflectionAttemptCount | SkipJsonSchema[None] = None
    # Null is a MEANINGFUL update here: it switches the agent to inherit the
    # tenant/global judge. Exempted from the null-guard below.
    reflection_model: JsonSchemaModelId | None = None
    image_generation_model: ImageGenerationModelId | None = None
    reflection_criteria: ReflectionCriteria | SkipJsonSchema[None] = None
    require_approval: StrictBool | SkipJsonSchema[None] = Field(
        default=None,
        description="Tenant setting for delegation approval; overrides the decorator default on system sub-agents.",
    )
    voice: str | SkipJsonSchema[None] = None
    style: str | SkipJsonSchema[None] = None
    verbosity: str | SkipJsonSchema[None] = None
    prompt_chips: list[PromptChip] | None = Field(default=None, max_length=PROMPT_CHIP_MAX_ITEMS)

    @model_validator(mode="after")
    def reject_ambiguous_null_updates(self) -> Self:
        assignment_fields = set(_SubAgentAssignments.model_fields)
        # ``reflection_model`` is exempt: null is a real value (switch to
        # inherit the tenant/global judge), not "leave unchanged".
        # ``reflection_criteria`` is exempt too: null clears the rubric addendum.
        assignment_fields |= {"guardrail_ids"}
        invalid_fields = sorted(
            field_name
            for field_name in self.model_fields_set
            - assignment_fields
            - {"prompt_chips", "reflection_model", "image_generation_model", "reflection_criteria"}
            if getattr(self, field_name) is None
        )
        if invalid_fields:
            raise ValueError(
                f"Fields cannot be null; omit them to preserve existing values: {', '.join(invalid_fields)}"
            )
        return self

    @field_validator("guardrail_ids")
    @classmethod
    def validate_guardrail_ids_setting(cls, value: list[str] | None) -> list[str] | None:
        validated = cast(list[str] | None, validate_optional_id_list(value, "guardrail_ids"))
        if validated is not None and len(validated) != len(set(validated)):
            raise ValueError("'guardrail_ids' cannot contain duplicate values")
        return validated

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return cast(str | None, validate_exact_non_empty_string(value, "name", required=False))

    @field_validator("voice")
    @classmethod
    def validate_voice_setting(cls, value: str | None) -> str | None:
        return validate_voice(value) if value is not None else None

    @field_validator("style")
    @classmethod
    def validate_style_setting(cls, value: str | None) -> str | None:
        return validate_style(value) if value is not None else None

    @field_validator("verbosity")
    @classmethod
    def validate_verbosity_setting(cls, value: str | None) -> str | None:
        return validate_verbosity(value) if value is not None else None

    @field_validator("llm_config")
    @classmethod
    def validate_llm_config_setting(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_llm_config_update(value) if value is not None else None


class SubAgentResponse(BaseModel):
    """Response model for sub-agent operations.

    ``display_name`` is server-resolved (tenant override → decorator
    label → humanized class name). See
    :mod:`framework.agents.display_name`.
    """

    id: str  # Sub-agent UUID (cleaner API - maps from agent_id in database)
    name: str
    label: str | None
    display_name: str
    description: str
    icon: str | None
    icon_type: str | None = None  # heroicon, custom, provider, emoji, url
    icon_url: str | None = None  # URL to custom SVG if icon_type is custom/provider
    icon_display: str | None = None  # Display value for the icon
    icon_color: str | None = None
    is_system_agent: bool
    created_by_user_id: str | None  # Auth0 user ID
    inherits_parent_tools: bool = Field(
        description=(
            "True when this agent carries no tools of its own and instead inherits the "
            "dispatching parent's tool scope, making it unusable as a chat root."
        )
    )
    tool_count: int = Field(description=AGENT_TOOL_COUNT_DESCRIPTION)
    enabled: bool
    kb_retrieval_options: KBRetrievalOptions = Field(default_factory=KBRetrievalOptions)
    enable_reflection: bool
    retrieval_mode: RetrievalMode = "both"
    # Stored value: null for an inheriting agent, a concrete id when pinned.
    reflection_model: JsonSchemaModelId | None
    image_generation_model: ImageGenerationModelId | None
    reflection_criteria: str | None
    tenant_configurable_llm: bool
    require_approval: bool
    voice: str
    style: str
    verbosity: str
    prompt_chips: list[PromptChip]
    prompt_chips_source: PromptChipSource
    tool_ids: list[str]
    kb_ids: list[str]
    skill_ids: list[str]
    artifact_ids: list[str]
    guardrail_ids: list[str]
    created_at: str
    updated_at: str


class SubAgentConfigResponse(BaseModel):
    """Complete sub-agent configuration with derived assignment state."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None
    icon: str | None
    llm_config: dict[str, Any]
    tenant_configurable_llm: bool
    memory_policy: MemoryPolicy
    retrieval_mode: RetrievalMode = "both"
    max_turns: int
    voice: str
    style: str
    verbosity: str
    prompt_chips: list[PromptChip]
    prompt_chips_source: PromptChipSource
    default_prompt_chips: list[PromptChip]
    kb_retrieval_options: KBRetrievalOptions = Field(default_factory=KBRetrievalOptions)
    enable_reflection: bool
    # Stored value: null for an inheriting agent, a concrete id when pinned.
    reflection_model: JsonSchemaModelId | None
    image_generation_model: ImageGenerationModelId | None
    reflection_criteria: str | None
    require_approval: bool
    max_reflection_attempts: int
    tool_ids: list[str]
    kb_ids: list[str]
    skill_ids: list[str]
    artifact_ids: list[str]
    guardrail_ids: list[str]
    tool_count: int = Field(description=AGENT_TOOL_COUNT_DESCRIPTION)
    sub_agent_count: int
    parent_ids: list[str]


async def _build_sub_agent_response(
    agent: AgentConfig,
    kb_ids: list[str],
    skill_ids: list[str],
    artifact_ids: list[str],
    guardrail_ids: list[str],
    tool_assignments: ActiveAgentToolAssignments,
    *,
    tenant_override: str | None | _Sentinel = _UNSET,
    enabled: bool = True,
) -> SubAgentResponse:
    """Build a consistent SubAgentResponse from an AgentConfig + resolved KB IDs.

    ``tenant_override`` is read from ``tenant_config.agent_display_names``
    when not supplied — pass the resolved value (or ``None``) when calling
    in a batch so each row doesn't repeat the lookup.
    """
    if isinstance(tenant_override, _Sentinel):
        tenant_override = await get_agent_display_name_override(agent.name)
    icon_metadata = get_icon_metadata(
        icon=agent.icon,
        icon_type=agent.icon_type,
        icon_color=agent.icon_color,
    )
    display_name = resolve_agent_display_name(
        name=agent.name,
        decorator_label=getattr(agent, "label", None),
        tenant_override=tenant_override,
    )
    visible_tool_ids = exposed_tool_assignment_ids(tool_assignments)
    return SubAgentResponse(
        id=agent.id,
        name=agent.name,
        label=agent.label,
        display_name=display_name,
        description=agent.description or "",
        icon=icon_metadata.get("icon"),
        icon_type=icon_metadata.get("type"),
        icon_url=icon_metadata.get("url"),
        icon_display=icon_metadata.get("display"),
        icon_color=agent.icon_color,
        is_system_agent=agent.is_system_agent,
        created_by_user_id=agent.created_by_user_id,
        inherits_parent_tools=AgentFactory.inherits_parent_tools(agent.name),
        tool_count=len(visible_tool_ids),
        enabled=enabled,
        kb_retrieval_options=agent.kb_retrieval_options,
        enable_reflection=agent.enable_reflection,
        retrieval_mode=agent.retrieval_mode,
        reflection_model=agent.reflection_model,
        image_generation_model=agent.image_generation_model,
        reflection_criteria=agent.reflection_criteria,
        tenant_configurable_llm=agent.tenant_configurable_llm,
        require_approval=_requires_delegation_approval(agent),
        voice=agent.voice,
        style=agent.style,
        verbosity=agent.verbosity,
        prompt_chips=effective_prompt_chips(agent.prompt_chips),
        prompt_chips_source=prompt_chip_source(agent.prompt_chips),
        tool_ids=visible_tool_ids,
        kb_ids=kb_ids,
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
        guardrail_ids=guardrail_ids,
        created_at=_agent_timestamp(agent.created_at, "created_at"),
        updated_at=_agent_timestamp(agent.updated_at, "updated_at"),
    )


async def _load_sub_agent_assignments(
    db: Any,
    agent_id: str,
) -> tuple[list[str], list[str], list[str], list[str], ActiveAgentToolAssignments]:
    kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_snapshots = await asyncio.gather(
        db.get_knowledge_bases(agent_id),
        db.get_skills(agent_id),
        db.get_artifacts(agent_id),
        db.get_guardrails(agent_id),
        get_active_agent_tool_assignments(db, [agent_id]),
    )
    artifact_ids = await exposed_artifact_assignment_ids(db, artifact_ids)
    kb_ids = runtime_visible_knowledge_base_ids(kb_ids)
    return (
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        require_active_agent_tool_assignments(tool_snapshots, agent_id),
    )


async def _load_list_sub_agent_assignments(
    db: Any,
    agent_ids: list[str],
    *,
    session=None,
) -> dict[str, tuple[list[str], list[str], list[str], list[str], ActiveAgentToolAssignments]]:
    """Load each resource type once and omit children no longer active."""
    async with session_scope(db, session) as scoped_session:
        kb_ids_by_agent_id = await db.get_knowledge_bases_by_agent_ids(agent_ids, session=scoped_session)
        skill_ids_by_agent_id = await db.get_skills_by_agent_ids(agent_ids, session=scoped_session)
        artifact_ids_by_agent_id = await db.get_artifacts_by_agent_ids(agent_ids, session=scoped_session)
        guardrail_ids_by_agent_id = await db.get_guardrails_by_agent_ids(agent_ids, session=scoped_session)
        tool_snapshots = await get_active_agent_tool_assignments(db, agent_ids, session=scoped_session)
        artifact_ids_by_agent_id = await exposed_artifact_assignment_ids_by_agent(
            db, artifact_ids_by_agent_id, session=scoped_session
        )
    kb_ids_by_agent_id = {
        agent_id: runtime_visible_knowledge_base_ids(kb_ids) for agent_id, kb_ids in kb_ids_by_agent_id.items()
    }
    return {
        agent_id: (
            kb_ids_by_agent_id[agent_id],
            skill_ids_by_agent_id[agent_id],
            artifact_ids_by_agent_id[agent_id],
            guardrail_ids_by_agent_id[agent_id],
            tool_snapshots[agent_id],
        )
        for agent_id in agent_ids
        if agent_id in tool_snapshots
    }


async def _require_sub_agent_control_plane_admin(current_user: AuthenticatedPrincipal) -> None:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for sub-agent changes.")


async def _require_user_or_sub_agent_control_plane_admin(current_principal: AuthenticatedPrincipal) -> None:
    """Allow normal users, or M2M principals with tenant-admin scope."""
    if current_principal.principal_type == "user":
        return
    await _require_sub_agent_control_plane_admin(current_principal)


async def _require_sub_agent_delete_permission(current_user: AuthenticatedPrincipal, agent: AgentConfig) -> None:
    """Allow a sub-agent's creator or a tenant admin to delete it."""
    if is_main_agent(agent):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot delete MainAgent")
    if agent.created_by_user_id is not None and agent.created_by_user_id == current_user.user_id:
        return
    if await is_tenant_admin_principal(
        current_user,
        detail="Only a sub-agent's creator or a tenant admin may delete it.",
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only a sub-agent's creator or a tenant admin may delete it.",
    )


async def _require_related_sub_agent(
    parent_agent_id: str,
    subagent_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    include_disabled: bool = False,
    allow_admin_fallback: bool = False,
) -> AgentConfig:
    """Admit both active identities before reading their strict relationship."""
    db = await get_database()
    async with db.async_session_factory() as session:
        await get_active_agent_config(parent_agent_id, session=session)
        child = await get_active_agent_config(subagent_id, session=session)
        related = await SubAgentService.relationship_exists(
            parent_agent_id, subagent_id, include_disabled=include_disabled, session=session
        )
        if not related and allow_admin_fallback:
            await _require_sub_agent_control_plane_admin(current_user)
            related = await SubAgentService.relationship_exists(
                parent_agent_id, subagent_id, include_disabled=True, session=session
            )
            if not related and not is_main_agent(child):
                parents = await SubAgentService.list_active_parent_ids_by_child([subagent_id], session=session)
                related = not parents.get(subagent_id)
        if not related:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Sub-agent '{subagent_id}' is not assigned to parent agent '{parent_agent_id}'",
            )
        return child


async def _get_parent_and_runtime_sub_agent(parent_agent_id: str, subagent_id: str):
    """Load a parent runtime agent and one sub-agent through the parent's scoped registry."""
    parent_agent = await get_agent_by_id(parent_agent_id)
    sub_agent = await require_sub_agent(parent_agent, subagent_id)
    return parent_agent, sub_agent


@router.get("", response_model=list[SubAgentResponse])
async def list_sub_agents(
    id: str = Path(..., description="Parent agent ID"),
    include_disabled: Annotated[
        bool,
        Query(description="Include disabled sub-agent relationships for admin settings"),
    ] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    http_request: Request = None,
):
    """
    List all sub-agents for a parent agent.

    Returns system sub-agents + tenant's custom sub-agents.
    System sub-agents are code-managed and cannot be edited or deleted.
    """
    if include_disabled:
        await _require_sub_agent_control_plane_admin(current_user)
    else:
        await _require_user_or_sub_agent_control_plane_admin(current_user)
    # Before the lease: first-request bootstrap must never nest inside it.
    await get_agent_registry().ensure_tenant_ready()
    db = await get_database()
    async with db.async_session_factory() as session:
        await get_active_agent_config(id, session=session)
        relationships = await SubAgentService.list_sub_agent_relationships(
            parent_agent_id=id,
            include_system_agents=True,
            include_disabled=include_disabled,
            session=session,
        )
        if include_disabled:
            listed_ids = {agent.id for agent, _enabled in relationships}
            relationships.extend(
                (agent, False)
                for agent in await SubAgentService.list_unassigned_agents(session=session)
                if agent.id not in listed_ids
            )
        relationships = [
            (agent, enabled) for agent, enabled in relationships if agent_is_accessible(agent.name, current_user)
        ]
        resource_assignments = await _load_list_sub_agent_assignments(
            db, [agent.id for agent, _enabled in relationships], session=session
        )
        overrides = await get_agent_display_name_overrides(session=session)
    all_kb_ids = list(dict.fromkeys(kb_id for assignments in resource_assignments.values() for kb_id in assignments[0]))
    visible_kb_ids = set(await visible_knowledge_base_ids(http_request, current_user, all_kb_ids))

    result: list[SubAgentResponse] = []
    for agent, enabled in relationships:
        assignments = resource_assignments.get(agent.id)
        if assignments is None:
            logger.warning(f"Skipping sub-agent '{agent.id}' that became inactive while listing relationships")
            continue
        kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = assignments
        kb_ids = [kb_id for kb_id in kb_ids if kb_id in visible_kb_ids]
        result.append(
            await _build_sub_agent_response(
                agent,
                kb_ids,
                skill_ids,
                artifact_ids,
                guardrail_ids,
                tool_assignments,
                tenant_override=overrides.get(agent.name),
                enabled=enabled,
            )
        )
    return result


@router.post("", response_model=SubAgentResponse, status_code=status.HTTP_201_CREATED)
async def create_sub_agent(
    request: SubAgentCreateRequest,
    id: str = Path(..., description="Parent agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    http_request: Request = None,
):
    """
    Create a new user sub-agent.

    Creates a dynamic sub-agent without requiring Python code.
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        if request.parent_ids and id not in request.parent_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="parent_ids must include the parent agent from the request path",
            )
        created = await SubAgentService.create_sub_agent(
            parent_agent_id=id,
            user_id=current_user.user_id,
            name=request.name,
            description=request.description,
            enabled=request.enabled,
            label=request.label,
            llm_config=request.llm_config,
            memory_policy=request.memory_policy,
            retrieval_mode=request.retrieval_mode,
            icon=request.icon,
            icon_type=request.icon_type,
            icon_color=request.icon_color,
            animation_type=request.animation_type,
            kb_retrieval_options=request.kb_retrieval_options,
            enable_reflection=request.enable_reflection,
            max_reflection_attempts=request.max_reflection_attempts,
            reflection_model=request.reflection_model,
            image_generation_model=request.image_generation_model,
            reflection_criteria=request.reflection_criteria,
            require_approval=request.require_approval,
            voice=request.voice,
            style=request.style,
            verbosity=request.verbosity,
            prompt_chips=request.prompt_chips,
            tool_ids=request.tool_ids,
            kb_ids=request.kb_ids,
            skill_ids=request.skill_ids,
            artifact_ids=request.artifact_ids,
            guardrail_ids=request.guardrail_ids,
            parent_ids=request.parent_ids,
            tool_approval_overrides=request.tool_approval_overrides,
            block_ids=request.block_ids,
            block_mutations=(
                [mutation.model_dump(exclude_unset=True) for mutation in request.block_mutations]
                if request.block_mutations is not None
                else None
            ),
            authorize_kb_assignment=await knowledge_base_assignment_authorizer(http_request, current_user),
        )
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except (InvalidToolAssignmentsError, InvalidPromptCompositionError) as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e

    await _invalidate_subagent_runtime_caches(id, created.id, *(request.parent_ids or []))

    db = await get_database()
    kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = await _load_sub_agent_assignments(db, created.id)
    kb_ids = await visible_knowledge_base_ids(http_request, current_user, kb_ids)
    return await _build_sub_agent_response(
        created,
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        tool_assignments,
        enabled=request.enabled,
    )


@router.get("/{subagent_id}", response_model=SubAgentResponse)
async def get_sub_agent(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    http_request: Request = None,
):
    """
    Get sub-agent details.
    """
    await _require_user_or_sub_agent_control_plane_admin(current_user)
    db = await get_database()
    agent = await _require_related_sub_agent(id, subagent_id, current_user)

    kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = await _load_sub_agent_assignments(db, agent.id)
    kb_ids = await visible_knowledge_base_ids(http_request, current_user, kb_ids)
    return await _build_sub_agent_response(
        agent,
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        tool_assignments,
    )


class SubAgentAvailabilityUpdate(ResourceAvailabilityUpdate):
    pass


@router.patch("/{subagent_id}/enabled", response_model=SubAgentResponse)
async def update_sub_agent_enabled(
    request: SubAgentAvailabilityUpdate,
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    http_request: Request = None,
):
    """Enable or disable a sub-agent relationship for this parent agent."""
    await _require_sub_agent_control_plane_admin(current_user)
    agent = await _require_related_sub_agent(id, subagent_id, current_user, include_disabled=True)
    db = await get_database()
    try:
        updated = await SubAgentService.set_relationship_enabled(id, subagent_id, request.enabled)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent relationship not found")

    await _invalidate_subagent_runtime_caches(id, subagent_id)

    kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = await _load_sub_agent_assignments(db, agent.id)
    kb_ids = await visible_knowledge_base_ids(http_request, current_user, kb_ids)
    return await _build_sub_agent_response(
        agent,
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        tool_assignments,
        enabled=request.enabled,
    )


@router.get("/{subagent_id}/config", response_model=SubAgentConfigResponse)
async def get_sub_agent_config(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    http_request: Request = None,
):
    """
    Get complete sub-agent configuration (tenant-aware).

    Returns detailed configuration including LLM settings, capabilities, and tool assignments.
    """
    await _require_user_or_sub_agent_control_plane_admin(current_user)
    agent = await _require_related_sub_agent(id, subagent_id, current_user, allow_admin_fallback=True)

    db = await get_database()
    assignment_ids, parent_ids = await asyncio.gather(
        _load_sub_agent_assignments(db, subagent_id),
        visible_parent_agent_ids(subagent_id, current_user),
    )
    kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = assignment_ids
    kb_ids = await visible_knowledge_base_ids(http_request, current_user, kb_ids)

    sub_config = agent
    child_sub_agents = await SubAgentService.list_sub_agents(subagent_id)
    visible_tool_ids = exposed_tool_assignment_ids(tool_assignments)
    return SubAgentConfigResponse(
        name=agent.name,
        description=agent.description,
        icon=agent.icon,
        llm_config=config_to_dict(sub_config.llm_config),
        tenant_configurable_llm=agent.tenant_configurable_llm,
        memory_policy=sub_config.memory_policy,
        retrieval_mode=sub_config.retrieval_mode,
        max_turns=sub_config.max_turns,
        voice=sub_config.voice,
        style=sub_config.style,
        verbosity=sub_config.verbosity,
        prompt_chips=effective_prompt_chips(sub_config.prompt_chips),
        prompt_chips_source=prompt_chip_source(sub_config.prompt_chips),
        default_prompt_chips=list(DEFAULT_PROMPT_CHIPS),
        kb_retrieval_options=sub_config.kb_retrieval_options,
        enable_reflection=sub_config.enable_reflection,
        reflection_model=sub_config.reflection_model,
        image_generation_model=sub_config.image_generation_model,
        reflection_criteria=sub_config.reflection_criteria,
        require_approval=_requires_delegation_approval(agent),
        max_reflection_attempts=sub_config.max_reflection_attempts,
        tool_ids=visible_tool_ids,
        kb_ids=kb_ids,
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
        guardrail_ids=guardrail_ids,
        tool_count=len(visible_tool_ids),
        sub_agent_count=sum(agent_is_accessible(child.name, current_user) for child in child_sub_agents),
        parent_ids=parent_ids,
    )


@router.patch("/{subagent_id}", response_model=SubAgentResponse)
async def update_sub_agent(
    request: SubAgentUpdateRequest,
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    http_request: Request = None,
):
    """
    Update a sub-agent.

    System sub-agents accept tenant-owned memory and reflection preferences, parent
    assignments, resource assignments, and ``require_approval``; the rest of their
    code-managed configuration remains immutable.
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        original_parent_ids = await SubAgentService.list_parent_agent_ids(subagent_id)
        updates = request.model_dump(exclude_none=True)
        if "prompt_chips" in request.model_fields_set and request.prompt_chips is None:
            updates["prompt_chips"] = None
        # Explicit null on reflection_model means "switch to inherit" — carry it
        # through the exclude_none dump so the column is cleared, not preserved.
        if "image_generation_model" in request.model_fields_set:
            updates["image_generation_model"] = request.image_generation_model
        if "reflection_model" in request.model_fields_set and request.reflection_model is None:
            updates["reflection_model"] = None
        # Explicit null or empty string on reflection_criteria means "clear the
        # rubric addendum" — store NULL so the cleared state is consistent, and
        # carry it through the exclude_none dump.
        if "reflection_criteria" in request.model_fields_set and not request.reflection_criteria:
            updates["reflection_criteria"] = None
        updated = await SubAgentService.update_sub_agent(
            agent_id=subagent_id,
            updates=updates,
            parent_agent_id=id,
            authorize_kb_assignment=await knowledge_base_assignment_authorizer(http_request, current_user),
            allow_unassigned=True,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except InvalidToolAssignmentsError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
    except ReasoningNotSupportedError:
        raise
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent not found")

    await _invalidate_subagent_runtime_caches(id, subagent_id, *original_parent_ids, *(request.parent_ids or []))

    db = await get_database()
    assignment_ids, relationship_enabled = await asyncio.gather(
        _load_sub_agent_assignments(db, updated.id),
        SubAgentService.get_relationship_enabled(id, updated.id),
    )
    # The authorized update may target an agent with no parent assignment.
    # Match the admin list: no relationship means delegation is not enabled.
    kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = assignment_ids
    kb_ids = await visible_knowledge_base_ids(http_request, current_user, kb_ids)
    return await _build_sub_agent_response(
        updated,
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        tool_assignments,
        enabled=relationship_enabled is True,
    )


@router.delete("/{subagent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sub_agent(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    Delete a sub-agent.

    A sub-agent's creator or a tenant admin may delete it. System agents and
    MainAgent cannot be deleted.
    """
    try:
        db = await get_database()
        agent = await db.get_agent(subagent_id)
        if agent is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent not found")
        await _require_sub_agent_delete_permission(current_user, agent)
        parent_ids = await SubAgentService.list_parent_agent_ids(subagent_id)
        success = await SubAgentService.delete_sub_agent(
            agent_id=subagent_id,
            parent_agent_id=id,
            allow_unassigned=await is_tenant_admin_principal(
                current_user, detail="Tenant admin permission required to manage parentless agents."
            ),
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e

    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent not found")

    await _invalidate_subagent_runtime_caches(id, subagent_id, *parent_ids)

    return None


@router.get("/{subagent_id}/tools")
async def list_subagent_tools(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """List the sub-agent's direct tool assignments."""
    await _require_user_or_sub_agent_control_plane_admin(current_user)
    catalog = await _read_tool_catalogs(id, include_resource_graph=False, child_id=subagent_id)
    entries, assignment_sets = catalog.entries, catalog.assignments
    child_id = next(key for key in entries if key != id)
    child = entries[child_id]
    source = id if getattr(child.implementation, "_inherit_parent_tools", False) else child_id
    manager = await _materialize_tool_catalog(entries[source], assignment_sets[source])
    assignment_names = {name for name, state in assignment_sets[child_id].items() if state.enabled}
    return [
        tool
        for tool in manager.list_tools(format="api")
        if tool["name"] in assignment_names and is_tool_exposed_in_catalog(tool["name"])
    ]


class ToolAssignmentRequest(BaseModel):
    """Request to assign a tool to a sub-agent."""

    model_config = ConfigDict(extra="forbid")

    tool_identifier: str = Field(..., min_length=1, max_length=255, description="Tool ID to assign")

    @field_validator("tool_identifier")
    @classmethod
    def validate_tool_identifier(cls, value: str) -> str:
        return cast(str, validate_exact_non_empty_string(value, "tool_identifier", required=True))


@router.post("/{subagent_id}/tools")
async def assign_tool_to_subagent(
    request: ToolAssignmentRequest,
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    Assign an existing tool to a sub-agent.

    The tool must exist on the parent agent (MainAgent).
    """
    await _require_sub_agent_control_plane_admin(current_user)
    agent, sub_agent = await _get_parent_and_runtime_sub_agent(id, subagent_id)

    try:
        uuid.UUID(request.tool_identifier)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tool '{request.tool_identifier}' not found on parent agent",
        ) from None
    entry = agent.tool_manager.get_tool_by_id(request.tool_identifier)
    if not entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tool '{request.tool_identifier}' not found on parent agent",
        )
    if entry.role != ExecutionType.TOOL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only tools can be assigned through this endpoint",
        )
    tool = cast(Tool, entry)
    if not is_tool_exposed_in_catalog(tool.name):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tool '{request.tool_identifier}' not found on parent agent",
        )

    # Check if already assigned
    if sub_agent.tool_manager.has_tool_id(tool.id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"Tool '{tool.name}' already assigned to sub-agent"
        )

    db = await get_database()
    try:
        assigned = await db.assign_tool_to_agent(subagent_id, tool.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if not assigned:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Sub-agent '{subagent_id}' not found")

    sub_agent.register_tool(tool)

    await _invalidate_subagent_runtime_caches(id, subagent_id)

    logger.info(f"Assigned tool '{tool.name}' to sub-agent '{subagent_id}'")
    return {"message": f"Tool '{tool.name}' assigned successfully", "tool_name": tool.name}


@router.delete("/{subagent_id}/tools/{tool_identifier}")
async def remove_tool_from_subagent(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    tool_identifier: str = Path(..., description="Tool ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    Remove a tool assignment from a sub-agent.

    This doesn't delete the tool, just removes it from the sub-agent.
    """
    await _require_sub_agent_control_plane_admin(current_user)
    _, sub_agent = await _get_parent_and_runtime_sub_agent(id, subagent_id)

    try:
        uuid.UUID(tool_identifier)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tool '{tool_identifier}' not found on sub-agent",
        ) from None
    tool = sub_agent.tool_manager.get_tool_by_id(tool_identifier)
    if not tool:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Tool '{tool_identifier}' not found on sub-agent"
        )
    if not is_tool_exposed_in_catalog(tool.name):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tool '{tool_identifier}' not found on sub-agent",
        )

    db = await get_database()
    try:
        unassigned = await db.unassign_tool_from_agent(subagent_id, tool.id)
    except RequiredToolError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if not unassigned:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Tool '{tool_identifier}' not assigned to sub-agent"
        )

    if not sub_agent.tool_manager.remove_tool(tool.name):
        logger.warning(
            f"Tool '{tool.name}' was removed from sub-agent '{subagent_id}' persistence but was missing from runtime"
        )

    await _invalidate_subagent_runtime_caches(id, subagent_id)

    logger.info(f"Removed tool '{tool.name}' from sub-agent '{subagent_id}'")
    return None


@router.get("/{subagent_id}/available-tools")
async def get_available_tools(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    Get catalog of parent-agent tools available for assignment to sub-agent.
    """
    await _require_user_or_sub_agent_control_plane_admin(current_user)
    catalog = await _read_tool_catalogs(
        id, include_resource_graph=False, child_id=subagent_id, include_parent_tools=True
    )
    entries, assignment_sets = catalog.entries, catalog.assignments
    child_id = next(key for key in entries if key != id)
    manager = await _materialize_tool_catalog(entries[id], assignment_sets[id])
    parent_tool_ids = {state.tool_id for state in assignment_sets[id].values() if state.enabled}
    assigned_tool_ids = {state.tool_id for state in assignment_sets[child_id].values() if state.enabled}
    tools = [
        tool
        for tool in manager.list_tools(format="api")
        if tool.get("role") == "tool"
        and tool.get("id") in parent_tool_ids
        and is_tool_exposed_in_catalog(tool.get("name", ""))
    ]

    # Mark which tools are currently assigned
    for tool in tools:
        tool["is_assigned"] = tool["id"] in assigned_tool_ids

    return {
        "tools": tools,
        "total": len(tools),
        "assigned_count": sum(tool["is_assigned"] for tool in tools),
        "scope": "parent_agent",
    }
