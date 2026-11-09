# pyright: reportArgumentType=false
"""
Agent Management Endpoints.

Agent info, removal, and configuration (``/agent/{id}``, ``/agent/{id}/config``). Tools live in
``app.endpoints.tools``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.endpoints.catalog_exposure import (
    exposed_artifact_assignment_ids_by_agent,
    exposed_tool_assignment_ids,
)
from app.endpoints.knowledge_bases.helpers import (
    knowledge_base_assignment_authorizer,
    visible_knowledge_base_ids,
)
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import (
    AgentConfigResponse,
    AgentConfigUpdate,
    _resolve_agent_db_id,
    config_to_dict,
    get_agent_by_id,
    get_agent_registry,
    invalidate_runtime_caches_after_commit,
    logger,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
from framework.agents.display_name import resolve_agent_display_name
from framework.agents.identity import is_main_agent
from framework.agents.registry_errors import DATABASE_UNAVAILABLE_ERRORS, AgentRegistryUnavailable
from framework.database.connection import get_database
from framework.integrations.availability import (
    agent_available_for_integrations,
)
from framework.llm.model_registry import (
    ReasoningNotSupportedError,
    apply_llm_config_update,
    require_tenant_owned_system_agent_llm_config_update,
)
from framework.models.agent_models import AgentInfo
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, effective_prompt_chips, prompt_chip_source
from framework.registry import tool_registry
from framework.services.admin_audit_log_service import record_audit_event
from framework.services.agent_catalog_service import (
    agent_metadata_lease,
    get_active_agent_catalog_entry,
)
from framework.services.agent_relationship_authority_service import (
    ActiveSubAgentRelationship,
    get_active_sub_agent_relationships,
)
from framework.services.agent_resource_tool_requirements import lock_catalog_resource_assignments
from framework.services.agent_tool_assignment_service import (
    ActiveAgentToolAssignments,
    get_active_agent_tool_assignments,
    require_active_agent_tool_assignments,
)
from framework.services.agent_tool_requirements import RequiredToolError
from framework.services.knowledge_base_assignments import (
    runtime_visible_knowledge_base_ids,
    validate_knowledge_base_ids,
)
from framework.services.subagent_service import (
    InvalidToolAssignmentsError,
    validate_artifact_ids,
    validate_guardrail_ids,
    validate_skill_ids,
    validate_tool_approval_overrides,
    validate_tool_ids,
)
from framework.services.tenant_config_service import get_agent_display_name_override, get_agent_display_name_overrides
from framework.utils.db_session import session_scope

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-management"],
    dependencies=[Depends(get_current_user)],
)


async def _invalidate_runtime_caches(*agent_ids: str, tools: bool = False) -> None:
    await invalidate_runtime_caches_after_commit(
        *agent_ids,
        tools=tools,
        operation="agent management mutation",
        tool_state=tool_registry,
        registry_factory=get_agent_registry,
    )


def _build_agent_config_response(
    agent,
    kb_ids: list[str],
    skill_ids: list[str],
    artifact_ids: list[str],
    guardrail_ids: list[str],
    tool_assignments: ActiveAgentToolAssignments,
    *,
    sub_agent_count: int | None = None,
) -> AgentConfigResponse:
    """Build an AgentConfigResponse from an agent and its resource junctions."""
    config = agent.config
    icon_color = getattr(agent, "icon_color", None) or getattr(config, "icon_color", None)
    visible_tool_ids = exposed_tool_assignment_ids(tool_assignments)
    return AgentConfigResponse(
        name=agent.name,
        description=agent.description,
        icon=agent.icon,
        icon_color=icon_color,
        llm_config=config_to_dict(config.llm_config),
        memory_policy=config.memory_policy,
        retrieval_mode=config.retrieval_mode,
        additional_context=config.additional_context,
        max_turns=config.max_turns,
        voice=config.voice,
        style=config.style,
        verbosity=config.verbosity,
        prompt_chips=effective_prompt_chips(config.prompt_chips),
        prompt_chips_source=prompt_chip_source(config.prompt_chips),
        default_prompt_chips=list(DEFAULT_PROMPT_CHIPS),
        kb_retrieval_options=config.kb_retrieval_options,
        enable_reflection=config.enable_reflection,
        max_reflection_attempts=config.max_reflection_attempts,
        reflection_model=config.reflection_model,
        reflection_criteria=config.reflection_criteria,
        tenant_configurable_llm=config.tenant_configurable_llm,
        tool_ids=visible_tool_ids,
        kb_ids=kb_ids,
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
        guardrail_ids=guardrail_ids,
        tool_count=len(visible_tool_ids),
        sub_agent_count=len(agent.list_sub_agents()) if sub_agent_count is None else sub_agent_count,
    )


async def _load_agent_resource_assignments(
    db: Any,
    agent_id: str,
    *,
    session: AsyncSession | None = None,
) -> tuple[list[str], list[str], list[str], list[str], ActiveAgentToolAssignments]:
    async with session_scope(db, session) as scoped:
        kb_ids = (await db.get_knowledge_bases_by_agent_ids([agent_id], session=scoped))[agent_id]
        skill_ids = (await db.get_skills_by_agent_ids([agent_id], session=scoped))[agent_id]
        artifact_ids = (await db.get_artifacts_by_agent_ids([agent_id], session=scoped))[agent_id]
        guardrail_ids = (await db.get_guardrails_by_agent_ids([agent_id], session=scoped))[agent_id]
        tool_snapshots = await get_active_agent_tool_assignments(db, [agent_id], session=scoped)
        artifact_ids = (await exposed_artifact_assignment_ids_by_agent(db, {agent_id: artifact_ids}, session=scoped))[
            agent_id
        ]
    return (
        runtime_visible_knowledge_base_ids(kb_ids),
        skill_ids,
        artifact_ids,
        guardrail_ids,
        require_active_agent_tool_assignments(tool_snapshots, agent_id),
    )


class _MissingOverride:
    """Marker meaning "caller did not supply a tenant_override" so the
    single-agent path can do the DB lookup itself, while a batch caller can
    pass an explicit ``None`` (meaning "no override exists") to skip it."""


_OVERRIDE_UNSET = _MissingOverride()


async def _build_agent_info(
    agent,
    agent_id: str,
    tool_assignments: ActiveAgentToolAssignments,
    *,
    tenant_override: str | None | _MissingOverride = _OVERRIDE_UNSET,
    sub_agent_count: int | None = None,
) -> AgentInfo:
    """Build an AgentInfo response from an agent instance.

    ``tenant_override`` lets a batch caller (e.g. list-agents) read the
    full override map once and thread the resolved value (or explicit
    ``None``) per agent — avoiding N+1 DB hits. When omitted, single-agent
    callers (e.g. ``GET /agent/{id}``) get an automatic lookup so the
    response stays consistent with the list endpoint.
    """
    from framework.utils.icon_resolver import get_icon_metadata

    if isinstance(tenant_override, _MissingOverride):
        tenant_override = await get_agent_display_name_override(agent.name)

    icon_color = getattr(agent, "icon_color", None) or getattr(agent.config, "icon_color", None)
    icon_metadata = get_icon_metadata(
        icon=agent.icon,
        icon_type=agent.icon_type,
        icon_color=icon_color,
    )
    display_name = resolve_agent_display_name(
        name=agent.name,
        decorator_label=getattr(agent, "label", None),
        tenant_override=tenant_override,
    )
    return AgentInfo(
        id=agent_id,
        name=agent.name,
        display_name=display_name,
        retrieval_mode=agent.config.retrieval_mode,
        description=agent.description,
        icon=icon_metadata.get("icon"),
        icon_type=icon_metadata.get("type"),
        icon_url=icon_metadata.get("url"),
        icon_display=icon_metadata.get("display"),
        icon_color=icon_color,
        tool_count=tool_assignments.tool_count,
        sub_agent_count=len(agent.list_sub_agents()) if sub_agent_count is None else sub_agent_count,
        capabilities={
            "reflection": agent.config.enable_reflection,
        },
        prompt_chips=effective_prompt_chips(agent.config.prompt_chips),
        prompt_chips_source=prompt_chip_source(agent.config.prompt_chips),
        default_prompt_chips=list(DEFAULT_PROMPT_CHIPS),
    )


async def _require_agent_control_plane_admin(current_user: AuthenticatedPrincipal) -> None:
    if getattr(current_user, "token_use", None) == "runtime_session":
        raise HTTPException(status_code=403, detail="Tenant admin permission required for agent control-plane changes.")
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for agent control-plane changes."
    )


async def _apply_agent_config_updates(
    agent_id: str,
    config_update: AgentConfigUpdate,
    *,
    authorize_kb_assignment=None,
) -> AgentConfigResponse:
    """Apply config updates to an agent and return the updated response."""
    db = await get_database()
    existing_agent = await db.get_agent(agent_id)
    if existing_agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    if existing_agent.is_system_agent:
        if not is_main_agent(existing_agent):
            allowed_system_fields = {
                "kb_retrieval_options",
                "memory_policy",
                "retrieval_mode",
                "enable_reflection",
                "max_reflection_attempts",
                "reflection_model",
                "reflection_criteria",
                "llm_config",
            }
            if config_update.model_fields_set - allowed_system_fields:
                raise HTTPException(status_code=403, detail="Cannot edit system agent configuration")
        if config_update.llm_config is not None and (
            is_main_agent(existing_agent) or not existing_agent.tenant_configurable_llm
        ):
            try:
                require_tenant_owned_system_agent_llm_config_update(
                    existing_agent.llm_config,
                    config_update.llm_config,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc

    prompt_chips_was_set = "prompt_chips" in config_update.model_fields_set
    updates = config_update.model_dump(exclude_none=True)
    if prompt_chips_was_set and config_update.prompt_chips is None:
        updates["prompt_chips"] = None
    # Explicit null on model overrides restores inheritance; preserve it through exclude_none.
    if "reflection_model" in config_update.model_fields_set and config_update.reflection_model is None:
        updates["reflection_model"] = None
    # Explicit null or empty string on reflection_criteria means "clear the rubric
    # addendum" — store NULL so the cleared state is consistent, and carry it
    # through the exclude_none dump.
    if "reflection_criteria" in config_update.model_fields_set and not config_update.reflection_criteria:
        updates["reflection_criteria"] = None
    resource_fields = config_update.model_fields_set & {
        "tool_ids",
        "kb_ids",
        "skill_ids",
        "artifact_ids",
        "guardrail_ids",
    }
    tool_resource_fields = resource_fields - {"guardrail_ids"}
    raw_tool_ids = updates.pop("tool_ids", None)
    raw_kb_ids = updates.pop("kb_ids", None)
    raw_skill_ids = updates.pop("skill_ids", None)
    raw_artifact_ids = updates.pop("artifact_ids", None)
    raw_guardrail_ids = updates.pop("guardrail_ids", None)
    raw_tool_approval_overrides = updates.pop("tool_approval_overrides", None)

    try:
        if "llm_config" in updates:
            updates["llm_config"] = apply_llm_config_update(
                existing_agent.llm_config,
                updates["llm_config"],
            )
        new_tool_ids = (
            await validate_tool_ids(db, raw_tool_ids, agent_id=agent_id) if "tool_ids" in resource_fields else None
        )
        new_kb_ids = (
            await validate_knowledge_base_ids(
                db,
                raw_kb_ids,
                agent_id=agent_id,
                authorize_assignment=authorize_kb_assignment,
            )
            if "kb_ids" in resource_fields
            else None
        )
        new_skill_ids = await validate_skill_ids(db, raw_skill_ids) if "skill_ids" in resource_fields else None
        new_artifact_ids = (
            await validate_artifact_ids(db, raw_artifact_ids, agent_id=agent_id)
            if "artifact_ids" in resource_fields
            else None
        )
        new_guardrail_ids = (
            await validate_guardrail_ids(db, raw_guardrail_ids, agent_id=agent_id)
            if "guardrail_ids" in resource_fields
            else None
        )
    except ReasoningNotSupportedError:
        raise
    except (InvalidToolAssignmentsError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if "icon_color" in updates:
        updates["metadata"] = {**(existing_agent.metadata or {}), "icon_color": updates.pop("icon_color")}

    async with db.async_session_factory() as session:
        try:
            await lock_catalog_resource_assignments(
                session,
                knowledge_base_ids=new_kb_ids,
                skill_ids=new_skill_ids,
                artifact_ids=new_artifact_ids,
                tool_ids=new_tool_ids if "tool_ids" in resource_fields else None,
            )
            if "llm_config" in updates or updates.get("is_active") is True:
                await db.lock_agent_model_policy_in_session(session)
            if new_kb_ids is not None:
                new_kb_ids = await validate_knowledge_base_ids(
                    db,
                    raw_kb_ids,
                    agent_id=agent_id,
                    session=session,
                    lock_for_assignment=True,
                    authorize_assignment=authorize_kb_assignment,
                )
            tool_approval_overrides = validate_tool_approval_overrides(raw_tool_approval_overrides)
            updated_agent = await db.update_agent_configuration_in_session(
                session,
                agent_id,
                updates,
                tool_ids=new_tool_ids if "tool_ids" in resource_fields else None,
                kb_ids=new_kb_ids,
                skill_ids=new_skill_ids,
                artifact_ids=new_artifact_ids,
                guardrail_ids=new_guardrail_ids,
                tool_approval_overrides=tool_approval_overrides,
            )
        except RequiredToolError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReasoningNotSupportedError:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if updated_agent is None:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
        await session.commit()

    await _invalidate_runtime_caches(agent_id, tools=bool(tool_resource_fields))

    agent = await get_agent_by_id(agent_id)
    resolved_agent_id = _resolve_agent_db_id(agent, agent_id)
    kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = await _load_agent_resource_assignments(
        db,
        resolved_agent_id,
    )

    return _build_agent_config_response(
        agent,
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        tool_assignments,
    )


# =============================================================================
# AGENT MANAGEMENT
# =============================================================================


async def _available_child_count(
    agent_id: str, parent_name: str, children: Sequence[ActiveSubAgentRelationship], principal: AuthenticatedPrincipal
) -> int:
    from framework.agents.access import agent_is_accessible

    children = [child for child in children if agent_is_accessible(child.child_name, principal)]
    if not AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED:
        return len(children)
    try:
        count = 0
        for child in children:
            if await agent_available_for_integrations(child.child_name, parent_agent_name=parent_name):
                count += 1
        return count
    except (*DATABASE_UNAVAILABLE_ERRORS, ValueError) as exc:
        # Availability ran inside the registry build before metadata reads were
        # split out. Preserve its retryable error after returning the lease.
        reason = "build" if isinstance(exc, ValueError) else "load"
        raise AgentRegistryUnavailable(
            f"Agent registry could not {reason} the requested agent.",
            operation="get_agent_by_id",
            agent_id=agent_id,
        ) from exc


@router.get("/{id}", response_model=AgentInfo)
async def get_agent_info(
    id: str = Path(..., description="The agent ID"), current_user: AuthenticatedPrincipal = Depends(get_current_user)
):
    """Get basic information about an agent."""
    db = await get_database()
    async with agent_metadata_lease(db, id) as session:
        agent = await get_active_agent_catalog_entry(id, session=session)
        assert agent.config.id is not None
        agent_id = agent.config.id
        assignments = await get_active_agent_tool_assignments(db, [agent_id], session=session)
        children = (await get_active_sub_agent_relationships(db, [agent_id], session=session))[agent_id]
        overrides = await get_agent_display_name_overrides(session=session)
    return await _build_agent_info(
        agent,
        agent_id,
        require_active_agent_tool_assignments(assignments, agent_id),
        tenant_override=overrides.get(agent.name),
        sub_agent_count=await _available_child_count(agent_id, agent.name, children, current_user),
    )


@router.delete("/{id}")
async def remove_agent(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """
    Delete an agent from the database.

    This will permanently remove the agent and invalidate any cached instances.
    System agents (MainAgent, MeetingsAgent, etc.) are protected
    and cannot be deleted.
    """
    await _require_agent_control_plane_admin(current_user)
    db = await get_database()
    agent = await db.get_agent(id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{id}' not found")

    if agent.is_system_agent:
        raise HTTPException(status_code=403, detail=f"Cannot delete system agent '{id}'. System agents are protected.")

    success = await db.delete_agent(id)

    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to delete agent '{id}'")

    registry = get_agent_registry()
    await registry.invalidate_cache(id)

    logger.info(f"Deleted agent: {agent.name} ({id})")

    return {"message": f"Agent '{agent.name}' deleted successfully", "agent_id": id}


@router.get("/{id}/config", response_model=AgentConfigResponse)
async def get_agent_config(
    id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),  # noqa: ARG001 — router auth plus explicit schema
    http_request: Request = None,
) -> AgentConfigResponse:
    """Get complete agent configuration."""
    db = await get_database()
    async with agent_metadata_lease(db, id) as session:
        agent = await get_active_agent_catalog_entry(id, session=session)
        assert agent.config.id is not None
        agent_id = agent.config.id
        kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = await _load_agent_resource_assignments(
            db, agent_id, session=session
        )
        children = (await get_active_sub_agent_relationships(db, [agent_id], session=session))[agent_id]
        kb_ids = await visible_knowledge_base_ids(http_request, current_user, kb_ids, session=session)
    return _build_agent_config_response(
        agent,
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        tool_assignments,
        sub_agent_count=await _available_child_count(agent_id, agent.name, children, current_user),
    )


@router.patch("/{id}/config", response_model=AgentConfigResponse)
async def patch_agent_config(
    config_update: AgentConfigUpdate,
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    http_request: Request = None,
) -> AgentConfigResponse:
    """
    Update main agent configuration (partial update, authenticated).

    Allows updating agent-owned settings and resource assignments. Prompt composition is managed by Prompt Builder.
    Requires authentication.
    """
    await _require_agent_control_plane_admin(current_user)
    before = await get_agent_config(id, current_user, http_request)
    response = await _apply_agent_config_updates(
        id,
        config_update,
        authorize_kb_assignment=await knowledge_base_assignment_authorizer(http_request, current_user),
    )
    response.kb_ids = await visible_knowledge_base_ids(http_request, current_user, response.kb_ids)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="agent.config.update",
        resource_type="agent",
        resource_id=id,
        before=before.model_dump(mode="json"),
        after=response.model_dump(mode="json"),
    )
    return response
