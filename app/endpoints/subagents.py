# pyright: reportArgumentType=false
"""
Sub-Agent Management Endpoints

Provides CRUD operations for dynamic sub-agents.
System sub-agents (code-based) are read-only.
"""

import asyncio
from datetime import datetime
from typing import Annotated, Any, cast
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, Field, StrictBool, field_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import (
    ResourceAvailabilityUpdate,
    config_to_dict,
    get_agent_by_id,
    get_agent_registry,
    require_sub_agent,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.agents.display_name import resolve_agent_display_name
from framework.database.connection import get_database
from framework.llm.model_registry import normalize_llm_config
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.personalization import DEFAULT_SUB_AGENT_VERBOSITY, validate_style, validate_verbosity, validate_voice
from framework.registry import tool_registry
from framework.services.subagent_service import InvalidToolAssignmentsError, SubAgentService
from framework.services.tenant_config_service import (
    get_agent_display_name_override,
    get_agent_display_name_overrides,
)
from framework.tools.tool import Tool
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


async def _invalidate_agent_caches_after_committed_mutation(operation: str, *agent_ids: str) -> None:
    registry = get_agent_registry()
    for agent_id in dict.fromkeys(agent_ids):
        try:
            await registry.invalidate_cache(agent_id)
        except Exception as exc:  # noqa: BLE001 - committed mutations should still return success.
            logger.warning(f"Failed to invalidate agent cache for '{agent_id}' after {operation}: {exc}")


def _tool_assignments_from_metadata(metadata: dict[str, Any], subagent_id: str) -> list[str]:
    raw_assignments = metadata.get("tool_assignments", [])
    if raw_assignments is None:
        return []
    if not isinstance(raw_assignments, list):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"agents.metadata.tool_assignments for sub-agent '{subagent_id}' must be a list",
        )
    return list(raw_assignments)


def _require_approval_from_metadata(agent: AgentConfig) -> bool:
    metadata = agent.metadata or {}
    value = metadata.get("require_approval", False)
    if not isinstance(value, bool):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"agents.metadata.require_approval for sub-agent '{agent.id}' must be a boolean",
        )
    return value


async def _set_subagent_tool_assignment_metadata(db, subagent_id: str, tool_name: str, *, assigned: bool) -> None:
    sub_agent_config = await db.get_agent(subagent_id)
    if sub_agent_config is None:
        return

    metadata = dict(sub_agent_config.metadata or {})
    current_assignments = _tool_assignments_from_metadata(metadata, subagent_id)
    if assigned:
        if tool_name in current_assignments:
            return
        updated_assignments = [*current_assignments, tool_name]
    else:
        if tool_name not in current_assignments:
            return
        updated_assignments = [name for name in current_assignments if name != tool_name]

    metadata["tool_assignments"] = updated_assignments
    updated = await db.update_agent(subagent_id, {"metadata": metadata, "tool_count": len(updated_assignments)})
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Sub-agent '{subagent_id}' not found")


class SubAgentCreateRequest(BaseModel):
    """Request model for creating a sub-agent."""

    name: str = Field(..., min_length=1, max_length=255, description="Sub-agent name")
    label: str | None = Field(default=None, max_length=255, description="Optional display label")
    description: str = Field(..., min_length=1, description="Sub-agent description")
    system_prompt: str | None = Field(None, description="Custom system prompt")
    llm_config: dict[str, Any] | None = Field(default=None, description="LLM configuration")
    icon: str | None = Field(default="users", description="UI icon name")
    icon_type: str | None = Field(default="heroicon", description="Icon type (heroicon, custom, provider, emoji, url)")
    icon_color: str | None = Field(default=None, description="Icon color (e.g., blue, red, green)")
    animation_type: str | None = Field(default=None, description="Icon animation type")
    enable_reflection: bool = Field(default=False, description="Enable reflection capability")
    require_approval: StrictBool = Field(default=False, description="Require approval before dispatch")
    voice: str = Field(default="default", description="Default response voice")
    style: str = Field(default="default", description="Default response structure")
    verbosity: str = Field(default=DEFAULT_SUB_AGENT_VERBOSITY, description="Default response length/detail")
    custom_instructions: str | None = Field(None, description="Custom instructions")
    tool_assignments: list[str] | None = Field(default=None, description="List of tool names to assign")
    knowledge_bases: list[str] | None = Field(default=None, description="List of KB IDs for retrieval")
    skill_ids: list[str] | None = Field(default=None, description="List of skill IDs to assign")
    artifact_ids: list[str] | None = Field(default=None, description="List of artifact type IDs to assign")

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
    def normalize_llm_config_setting(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return normalize_llm_config(value) if value is not None else None


class SubAgentUpdateRequest(BaseModel):
    """Request model for updating a sub-agent."""

    name: str | None = None
    label: str | None = Field(default=None, max_length=255, description="Optional display label")
    description: str | None = None
    system_prompt: str | None = None
    llm_config: dict[str, Any] | None = None
    icon: str | None = None
    icon_type: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    enable_reflection: bool | None = None
    require_approval: StrictBool | None = None
    voice: str | None = None
    style: str | None = None
    verbosity: str | None = None
    custom_instructions: str | None = None
    tool_assignments: list[str] | None = None
    knowledge_bases: list[str] | None = Field(default=None, description="List of KB IDs for retrieval")
    skill_ids: list[str] | None = Field(default=None, description="List of skill IDs to assign")
    artifact_ids: list[str] | None = Field(default=None, description="List of artifact type IDs to assign")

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
    def normalize_llm_config_setting(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return normalize_llm_config(value) if value is not None else None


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
    created_by_user_id: str | None  # Authenticated principal ID
    tool_count: int
    enabled: bool
    enable_reflection: bool
    require_approval: bool
    voice: str
    style: str
    verbosity: str
    tool_assignments: list[str] | None
    knowledge_bases: list[str]
    skill_ids: list[str]
    artifact_ids: list[str]
    created_at: str
    updated_at: str


async def _build_sub_agent_response(
    agent: AgentConfig,
    kb_ids: list[str],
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
        tool_count=agent.tool_count,
        enabled=enabled,
        enable_reflection=agent.enable_reflection,
        require_approval=_require_approval_from_metadata(agent),
        voice=agent.voice,
        style=agent.style,
        verbosity=agent.verbosity,
        tool_assignments=(agent.metadata or {}).get("tool_assignments", []),
        knowledge_bases=kb_ids,
        skill_ids=(agent.metadata or {}).get("skill_ids", []),
        artifact_ids=(agent.metadata or {}).get("artifact_ids", []),
        created_at=_agent_timestamp(agent.created_at, "created_at"),
        updated_at=_agent_timestamp(agent.updated_at, "updated_at"),
    )


async def _require_sub_agent_control_plane_admin(current_user: AuthenticatedPrincipal) -> None:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for sub-agent changes.")


async def _require_user_or_sub_agent_control_plane_admin(current_principal: AuthenticatedPrincipal) -> None:
    """Allow normal users, or M2M principals with tenant-admin scope."""
    if current_principal.principal_type == "user":
        return
    await _require_sub_agent_control_plane_admin(current_principal)


async def _require_related_sub_agent(
    parent_agent_id: str,
    subagent_id: str,
    *,
    include_disabled: bool = False,
) -> AgentConfig:
    """Require that a sub-agent belongs to the parent route scope."""
    try:
        return await SubAgentService.require_sub_agent(
            parent_agent_id,
            subagent_id,
            include_disabled=include_disabled,
        )
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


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
    await get_agent_by_id(id)
    db = await get_database()
    relationships = await SubAgentService.list_sub_agent_relationships(
        parent_agent_id=id,
        include_system_agents=True,
        include_disabled=include_disabled,
    )
    sub_agents = [agent for agent, _enabled in relationships]

    kb_id_lists = await asyncio.gather(
        *(db.get_knowledge_bases(a.id) for a in sub_agents),
        return_exceptions=True,
    )

    # Read the full override map once so the N response builds skip
    # individual lookups.
    overrides = await get_agent_display_name_overrides()

    result: list[SubAgentResponse] = []
    for (agent, enabled), kb_ids in zip(relationships, kb_id_lists, strict=True):
        if isinstance(kb_ids, Exception):
            logger.warning(f"Failed to load KB IDs for sub-agent '{agent.id}': {kb_ids}")
            kb_ids = []
        result.append(
            await _build_sub_agent_response(
                agent,
                kb_ids,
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
):
    """
    Create a new user sub-agent.

    Creates a dynamic sub-agent without requiring Python code.
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        created = await SubAgentService.create_sub_agent(
            parent_agent_id=id,
            user_id=current_user.user_id,
            name=request.name,
            description=request.description,
            label=request.label,
            system_prompt=request.system_prompt,
            llm_config=request.llm_config,
            icon=request.icon,
            icon_type=request.icon_type,
            icon_color=request.icon_color,
            animation_type=request.animation_type,
            enable_reflection=request.enable_reflection,
            require_approval=request.require_approval,
            voice=request.voice,
            style=request.style,
            verbosity=request.verbosity,
            custom_instructions=request.custom_instructions,
            tool_assignments=request.tool_assignments,
            knowledge_bases=request.knowledge_bases,
            skill_ids=request.skill_ids,
            artifact_ids=request.artifact_ids,
        )
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except InvalidToolAssignmentsError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e

    await _invalidate_agent_caches_after_committed_mutation("sub-agent create", id, created.id)
    tool_registry.invalidate_tenant_state()

    db = await get_database()
    kb_ids = await db.get_knowledge_bases(created.id)
    return await _build_sub_agent_response(created, kb_ids)


@router.get("/{subagent_id}", response_model=SubAgentResponse)
async def get_sub_agent(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    Get sub-agent details.
    """
    await _require_user_or_sub_agent_control_plane_admin(current_user)
    db = await get_database()
    agent = await _require_related_sub_agent(id, subagent_id)

    kb_ids = await db.get_knowledge_bases(agent.id)
    return await _build_sub_agent_response(agent, kb_ids)


class SubAgentAvailabilityUpdate(ResourceAvailabilityUpdate):
    pass


@router.patch("/{subagent_id}/enabled", response_model=SubAgentResponse)
async def update_sub_agent_enabled(
    request: SubAgentAvailabilityUpdate,
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Enable or disable a sub-agent relationship for this parent agent."""
    await _require_sub_agent_control_plane_admin(current_user)
    await get_agent_by_id(id)
    try:
        agent = await SubAgentService.require_sub_agent(id, subagent_id, include_disabled=True)
        updated = await SubAgentService.set_relationship_enabled(id, subagent_id, request.enabled)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent relationship not found")

    await _invalidate_agent_caches_after_committed_mutation("sub-agent enablement update", id, subagent_id)
    tool_registry.invalidate_tenant_state()

    db = await get_database()
    kb_ids = await db.get_knowledge_bases(agent.id)
    return await _build_sub_agent_response(agent, kb_ids, enabled=request.enabled)


@router.get("/{subagent_id}/config")
async def get_sub_agent_config(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    Get complete sub-agent configuration (tenant-aware).

    Returns detailed configuration including LLM settings, capabilities, and tool assignments.
    """
    await _require_user_or_sub_agent_control_plane_admin(current_user)
    try:
        agent = await _require_related_sub_agent(id, subagent_id)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        missing_exc = exc
        try:
            agent = await _require_related_sub_agent(id, subagent_id, include_disabled=True)
        except HTTPException as disabled_exc:
            if disabled_exc.status_code == status.HTTP_404_NOT_FOUND:
                raise missing_exc from disabled_exc
            raise
        await _require_sub_agent_control_plane_admin(current_user)

    db = await get_database()
    kb_ids = await db.get_knowledge_bases(subagent_id)

    sub_config = agent
    child_sub_agents = await SubAgentService.list_sub_agents(subagent_id)
    return {
        "name": agent.name,
        "description": agent.description,
        "icon": agent.icon,
        "llm_config": config_to_dict(sub_config.llm_config),
        "system_prompt": agent.system_prompt,
        "custom_instructions": sub_config.custom_instructions,
        "max_turns": sub_config.max_turns,
        "voice": sub_config.voice,
        "style": sub_config.style,
        "verbosity": sub_config.verbosity,
        "enable_reflection": sub_config.enable_reflection,
        "require_approval": _require_approval_from_metadata(agent),
        "max_reflection_attempts": sub_config.max_reflection_attempts,
        "knowledge_bases": kb_ids,
        "tool_count": agent.tool_count,
        "sub_agent_count": len(child_sub_agents),
    }


@router.patch("/{subagent_id}", response_model=SubAgentResponse)
async def update_sub_agent(
    request: SubAgentUpdateRequest,
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    Update a sub-agent.

    Can only update user sub-agents (not system sub-agents).
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        updated = await SubAgentService.update_sub_agent(
            agent_id=subagent_id,
            updates=request.model_dump(exclude_none=True),
            parent_agent_id=id,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except InvalidToolAssignmentsError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent not found")

    await _invalidate_agent_caches_after_committed_mutation("sub-agent update", id, subagent_id)
    tool_registry.invalidate_tenant_state()

    db = await get_database()
    kb_ids = await db.get_knowledge_bases(updated.id)
    relationship_enabled = await SubAgentService.get_relationship_enabled(id, updated.id)
    if relationship_enabled is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent relationship not found")
    return await _build_sub_agent_response(updated, kb_ids, enabled=relationship_enabled)


@router.delete("/{subagent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sub_agent(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    Delete a sub-agent.

    Can only delete user sub-agents (not system sub-agents).
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        success = await SubAgentService.delete_sub_agent(
            agent_id=subagent_id,
            parent_agent_id=id,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e

    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent not found")

    await _invalidate_agent_caches_after_committed_mutation("sub-agent delete", id, subagent_id)

    return None


@router.get("/{subagent_id}/tools")
async def list_subagent_tools(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """
    List tools assigned to a sub-agent.

    Returns only the tools directly assigned to this sub-agent.
    """
    await _require_user_or_sub_agent_control_plane_admin(current_user)
    _, sub_agent = await _get_parent_and_runtime_sub_agent(id, subagent_id)

    return sub_agent.tool_manager.list_tools(format="api")


class ToolAssignmentRequest(BaseModel):
    """Request to assign a tool to a sub-agent."""

    tool_identifier: str = Field(..., description="Tool ID to assign")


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

    # Check if already assigned
    if sub_agent.tool_manager.has_tool_id(tool.id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"Tool '{tool.name}' already assigned to sub-agent"
        )

    db = await get_database()
    assigned = await db.assign_tool_to_agent(subagent_id, tool.name)
    if not assigned:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Sub-agent '{subagent_id}' not found")
    try:
        await _set_subagent_tool_assignment_metadata(db, subagent_id, tool.name, assigned=True)
    except Exception:
        try:
            await db.unassign_tool_from_agent(subagent_id, tool.name)
        except Exception as rollback_exc:  # noqa: BLE001 - preserve the original metadata failure.
            logger.warning(
                f"Failed to roll back tool assignment row for '{tool.name}' on sub-agent '{subagent_id}': "
                f"{rollback_exc}"
            )
        raise

    sub_agent.register_tool(tool)

    # Invalidate tenant tool state so next agent creation picks up new assignments
    tool_registry.invalidate_tenant_state()
    await _invalidate_agent_caches_after_committed_mutation("sub-agent tool assignment", id, subagent_id)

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

    db = await get_database()
    unassigned = await db.unassign_tool_from_agent(subagent_id, tool.name)
    if not unassigned:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Tool '{tool_identifier}' not assigned to sub-agent"
        )
    try:
        await _set_subagent_tool_assignment_metadata(db, subagent_id, tool.name, assigned=False)
    except Exception:
        try:
            await db.assign_tool_to_agent(subagent_id, tool.name)
        except Exception as rollback_exc:  # noqa: BLE001 - preserve the original metadata failure.
            logger.warning(
                f"Failed to restore tool assignment row for '{tool.name}' on sub-agent '{subagent_id}': {rollback_exc}"
            )
        raise

    if not sub_agent.tool_manager.remove_tool(tool.name):
        logger.warning(
            f"Tool '{tool.name}' was removed from sub-agent '{subagent_id}' persistence but was missing from runtime"
        )

    # Invalidate tenant tool state so next agent creation picks up the removal
    tool_registry.invalidate_tenant_state()
    await _invalidate_agent_caches_after_committed_mutation("sub-agent tool removal", id, subagent_id)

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
    parent_agent, _ = await _get_parent_and_runtime_sub_agent(id, subagent_id)
    tools = [tool for tool in parent_agent.tool_manager.list_tools(format="api") if tool.get("role") == "tool"]

    # Get current tool assignments for this sub-agent
    db = await get_database()
    agent = await db.get_agent(subagent_id)

    current_assignments = []
    if agent and agent.metadata:
        current_assignments = agent.metadata.get("tool_assignments", [])

    # Mark which tools are currently assigned
    for tool in tools:
        tool["is_assigned"] = tool["name"] in current_assignments

    return {
        "tools": tools,
        "total": len(tools),
        "assigned_count": len(current_assignments),
        "scope": "parent_agent",
    }
