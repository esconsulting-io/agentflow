"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

import asyncio
import contextlib
from typing import Annotated, Any, Awaitable, cast
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.security import HTTPAuthorizationCredentials
import litellm

from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.knowledge_base_scope import (
    bind_knowledge_base_scope_authority,
    resolve_requested_agent_knowledge_base_scope,
)
from app.endpoints.knowledge_bases.helpers import visible_knowledge_base_ids
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.prompt_block_scope import bind_prompt_block_scope
from app.endpoints.request_context import set_resolved_request_tool_context
from app.endpoints.shared import (
    AgentPromptPreviewDefinition,
    PromptBlockCatalogItem,
    PromptBlocksResponse,
    PromptConfigurationDraft,
    PromptConfigurationRequest,
    PromptConfigurationResponse,
    PromptEditorStateResponse,
    ProspectiveSystemPromptPreviewRequest,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
    _add_memory_recall_to_turn,
    _resolve_agent_db_id,
    get_agent_by_id,
    logger,
    prompt_block_payloads_for_principal,
    require_sub_agent,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from app.schemas.knowledge_bases import resolve_agent_retrieval_options
from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
)
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.artifacts import list_artifacts
from framework.context.entity_resolvers import ContextRefResolution, resolve_entities
from framework.context.tool_context import (
    set_agent_id,
    set_agent_name,
    set_artifacts,
    set_knowledge_bases,
    set_memory_policy,
    set_personalization,
    set_runtime_resources,
    set_skills,
    set_tools,
)
from framework.database.base import ConversationRecallMatch, PromptConfigData
from framework.database.connection import get_database
from framework.execution.attachments import build_user_content
from framework.execution.request_preparation import (
    _build_request_context,
    _extract_personalization,
    _fetch_user_profile,
    _load_prompt_configs,
    _load_user_settings,
)
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.extensions import RequestUserProfile
from framework.extensions.catalog_exposure import is_artifact_exposed_in_catalog, is_tool_exposed_in_catalog
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from framework.knowledge.retrieval_mode import resolve_retrieval_mode
from framework.knowledge.scope_policy import runtime_principal_can_read_owner
from framework.knowledge_bases import list_knowledge_bases
from framework.llm.model_registry import supports_vision
from framework.memory.auto_recall import (
    auto_recall_archival_memory,
    auto_recall_conversations,
)
from framework.memory.recall import ArchivalRecallMatch
from framework.models.enums import ExecutionType
from framework.models.memory_policy import resolve_memory_policy
from framework.prompts.agent_targets import validate_agent_execution_role
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block_registry, wrap_prompt_block
from framework.prompts.builder import (
    build_prompt_preview as build_static_prompt_preview,
    validate_prompt_configuration,
)
from framework.prompts.catalog import (
    build_prompt_block_catalog,
    default_prompt_block_ids,
    project_prompt_block_ids,
    prompt_block_snapshots,
    prompt_catalog_revision,
)
from framework.prompts.catalog_projection import build_agent_prompt_catalog
from framework.prompts.configuration import validate_prompt_block_ids
from framework.prompts.context_aggregation import build_llm_input_with_context_tags
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import (
    build_registered_prompt_blocks,
    load_db_prompt_blocks,
    prompt_block_data_to_dict,
    registered_prompt_block_overrides,
    runtime_db_prompt_blocks,
    validate_prompt_block_rows,
)
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.resource_catalogs import (
    render_artifact_catalog,
    render_knowledge_base_catalog,
    render_skill_catalog,
)
from framework.prompts.runtime_blocks import (
    add_prompt_block_groups_to_request_context,
    merge_prompt_block_groups,
    route_configured_registered_prompt_blocks,
    route_prompt_blocks,
)
from framework.prompts.user_templates import (
    USER_PROMPT_TEMPLATE_INPUTS,
    render_prompt_block_templates,
    render_runtime_prompt_block_bodies,
)
from framework.registry import tool_registry
from framework.services.admin_audit_log_service import record_audit_event
from framework.services.agent_catalog_service import (
    AgentCatalogEntry,
    agent_metadata_read_session,
    get_active_agent_catalog_entry,
    get_active_sub_agent_catalog_entry,
)
from framework.services.prompt_config_service import (
    PromptConfigReadTimeout,
    PromptConfigRevisionConflict,
    get_prompt_config_service,
)
from framework.services.settings_service import get_settings_service
from framework.services.subagent_service import SubAgentService
from framework.services.tool_service import ToolService, tool_runtime_from_data
from framework.skills import filter_skills_for_runtime, list_skills
from framework.vision.message_formatter import is_ready_vision_file
from framework.vision.types import DEFAULT_VISION_MODEL
from tools.conversations._render import format_conversation_recall_best_effort

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["prompt-configuration"],
)
# Placeholder identity for computing a not-yet-created agent's default catalog.
# It must never collide with a real code agent name so ``is_registered`` stays
# False (configurable dynamic blocks default-target user-created agents) and no
# ``agents=[...]``-scoped block resolves to it.
_PROSPECTIVE_AGENT_NAME = "__prospective_agent__"
_RESOURCE_CATALOG_BLOCK_NAMES = ("available_skills", "available_artifacts", "available_knowledge_bases")
_PREVIEW_ARCHIVAL_RECALL_TIMEOUT = 5.0
_PREVIEW_CONVERSATION_RECALL_TIMEOUT = 5.0
# Bounds the format step (DB-bound conversation rehydrate); search-side
# timeout is _PREVIEW_CONVERSATION_RECALL_TIMEOUT above.
_PREVIEW_FORMAT_CONVERSATION_RECALL_TIMEOUT = 5.0


async def _require_prompt_admin(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> AuthenticatedPrincipal:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required")
    return current_user


async def _require_scoped_prompt_admin(
    request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Depends(_require_prompt_admin)],
) -> AuthenticatedPrincipal:
    return await bind_prompt_block_scope(request, current_user)


def _prompt_config_revision_conflict_response(exc: PromptConfigRevisionConflict, config_key: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "prompt_config_revision_conflict",
            "message": "Prompt configuration revision conflict",
            "resource_id": exc.resource_id or config_key,
            "current_revision": exc.current_revision,
            "last_updated": exc.last_updated.isoformat() if exc.last_updated is not None else None,
            "updated_by": exc.updated_by,
        },
    )


def _saved_prompt_configuration_invalid_response(exc: ValueError) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "prompt_configuration_invalid",
            "message": (
                "The saved prompt configuration references unavailable blocks. Open Prompt Builder to repair it."
            ),
            "error": str(exc),
        },
    )


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


async def _load_prompt_block_rows(agent_name: str, agent_id: str) -> list[dict[str, Any]]:
    return await load_db_prompt_blocks(
        agent_name,
        owner_agent_id=agent_id,
        include_disabled=True,
    )


async def _load_prompt_block_overrides(agent_name: str, agent_id: str) -> dict[str, dict[str, Any]]:
    return registered_prompt_block_overrides(await _load_prompt_block_rows(agent_name, agent_id))


def _role(agent: Agent | AgentCatalogEntry) -> str | None:
    return validate_agent_execution_role(agent.role)


async def _prompt_catalog(
    agent_name: str,
    agent_id: str | None,
    *,
    role: Any = None,
    rows: list[dict[str, Any]] | None = None,
) -> list[PromptBlockCatalogItem]:
    return await build_agent_prompt_catalog(agent_name, owner_agent_id=agent_id, role=role, rows=rows)


def _prompt_blocks_response(blocks: list[PromptBlockCatalogItem], *, agent_name: str) -> PromptBlocksResponse:
    """Project a catalog into the listing response consumed by the Prompt Builder."""
    return PromptBlocksResponse(
        blocks=blocks,
        block_ids=_get_default_prompt_config(blocks, agent_name=agent_name)["block_ids"],
        available_categories=sorted({block.category for block in blocks}),
        catalog_revision=prompt_catalog_revision(blocks),
        available_inputs=list(USER_PROMPT_TEMPLATE_INPUTS),
    )


def _get_default_prompt_config(catalog: list[PromptBlockCatalogItem], *, agent_name: str) -> dict[str, list[str]]:
    """Get configurable defaults in canonical cross-lane slot order.

    Build the catalog with the tenant's shared DB rows so their metadata
    overrides, including ``agents`` retargeting, shape the defaults.
    """
    return {"block_ids": default_prompt_block_ids(catalog, agent_name=agent_name)}


def _reconcile_saved_prompt_config(
    saved: dict[str, Any],
    *,
    catalog: list[PromptBlockCatalogItem],
) -> dict[str, Any]:
    """Validate saved composition against the current catalog without filtering it."""
    block_ids = validate_prompt_block_ids(saved["block_ids"], field_name="block_ids")
    try:
        effective_block_ids = project_prompt_block_ids(catalog, block_ids)
    except PromptBlockContractError as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": "Prompt configuration references unavailable blocks", "error": str(exc)},
        ) from exc
    return {
        "block_ids": block_ids,
        "effective_block_ids": effective_block_ids,
        "custom_instructions": saved["custom_instructions"],
        "last_updated": saved["last_updated"],
        "configuration_source": saved["configuration_source"],
        "revision": saved["revision"],
    }


async def _load_config(
    config_key: str,
    agent_name: str,
    *,
    role: Any = None,
) -> PromptConfigurationResponse:
    """Load the persisted prompt snapshot for an agent."""
    prompt_config_service = await get_prompt_config_service()
    saved_row = await prompt_config_service.get_tenant_prompt_config(agent_id=config_key)
    catalog = await _prompt_catalog(agent_name, config_key, role=role)
    return await _configuration_response(
        saved_row, catalog, agent_name, catalog_revision=prompt_catalog_revision(catalog)
    )


async def _configuration_response(
    saved_row: PromptConfigData | None,
    catalog: list[PromptBlockCatalogItem],
    agent_name: str,
    *,
    catalog_revision: str,
) -> PromptConfigurationResponse:
    prompt_config_service = await get_prompt_config_service()
    if saved_row is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "agent_prompt_snapshot_missing",
                "message": "This agent has no persisted prompt snapshot. Tenant bootstrap must repair it.",
            },
        )

    saved = prompt_config_service.to_runtime_config(saved_row)
    if saved["custom_instructions"] is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "prompt_builder_virtual_custom_instructions_unsupported",
                "message": "This block-authority configuration contains unsupported virtual custom instructions.",
            },
        )
    reconciled = _reconcile_saved_prompt_config(saved, catalog=catalog)
    return PromptConfigurationResponse(
        agent_name=agent_name,
        block_ids=reconciled["block_ids"],
        effective_block_ids=reconciled["effective_block_ids"],
        last_updated=reconciled["last_updated"],
        scope="tenant_default",
        configuration_source=reconciled["configuration_source"],
        revision=reconciled["revision"],
        catalog_revision=catalog_revision,
    )


async def _load_editor_state(agent_id: str, *, parent_id: str | None = None) -> PromptEditorStateResponse:
    db = await get_database()
    async with agent_metadata_read_session(db, agent_id=agent_id) as session:
        if parent_id is None:
            agent = await get_active_agent_catalog_entry(agent_id, session=session)
        else:
            agent = await get_active_sub_agent_catalog_entry(parent_id, agent_id, session=session)
        config_key = _resolve_agent_db_id(agent, agent_id)
        saved_row = await db.get_prompt_config(config_key, None, session=session)
        rows = await db.list_prompt_blocks(owner_agent_id=config_key, session=session)
    # Both projections consume the same durable snapshot after returning the lease.
    catalog = await _prompt_catalog(
        agent.name,
        config_key,
        role=_role(agent),
        rows=validate_prompt_block_rows([prompt_block_data_to_dict(row, include_body=True) for row in rows]),
    )
    blocks_response = _prompt_blocks_response(catalog, agent_name=agent.name)
    return PromptEditorStateResponse(
        catalog=blocks_response,
        configuration=await _configuration_response(
            saved_row, catalog, agent.name, catalog_revision=blocks_response.catalog_revision
        ),
    )


async def _build_prompt_preview(
    agent_name: str,
    request: PromptConfigurationDraft,
    *,
    agent_id: str,
    role: Any = None,
) -> dict[str, Any]:
    """Build the lightweight prompt-builder preview for root agents and sub-agents."""
    if request.block_mutations:
        prompt_config_service = await get_prompt_config_service()
        try:
            _, db_prompt_blocks = await prompt_config_service.preview_tenant_prompt_state(
                agent_id=agent_id,
                agent_name=agent_name,
                role=role,
                block_ids=request.block_ids,
                custom_instructions=None,
                block_mutations=[mutation.model_dump(exclude_unset=True) for mutation in request.block_mutations],
            )
        except (ValueError, PromptBlockContractError) as exc:
            raise HTTPException(
                status_code=400,
                detail={"message": "Invalid prompt block mutation", "error": str(exc)},
            ) from exc
    else:
        db_prompt_blocks = await load_db_prompt_blocks(
            agent_name,
            owner_agent_id=agent_id,
            include_disabled=True,
        )
    prompt_block_overrides = registered_prompt_block_overrides(db_prompt_blocks)
    catalog = build_prompt_block_catalog(
        agent_name=agent_name,
        role=role,
        prompt_block_overrides=prompt_block_overrides,
        db_prompt_blocks=db_prompt_blocks,
    )
    try:
        effective_block_ids = project_prompt_block_ids(catalog, request.block_ids)
    except PromptBlockContractError as exc:
        raise HTTPException(
            status_code=400,
            detail={"message": "Invalid prompt composition", "error": str(exc)},
        ) from exc
    catalog_by_id = {item.id: item for item in catalog}
    preview = build_static_prompt_preview(
        agent_name=agent_name,
        role=role,
        static_block_ids=[
            block_id for block_id in effective_block_ids if catalog_by_id[block_id].block_type == "static"
        ],
        prompt_block_overrides=prompt_block_overrides,
    )
    prompt_config = {"block_ids": request.block_ids}
    context_blocks_snapshot, _ = await build_registered_prompt_blocks(
        agent_name,
        owner_agent_id=agent_id,
        role=role,
        prompt_config=prompt_config,
        db_prompt_blocks=db_prompt_blocks,
    )
    dynamic_groups = route_configured_registered_prompt_blocks(
        context_blocks_snapshot,
        agent_name=agent_name,
        role=role,
        prompt_config=prompt_config,
        prompt_block_overrides=prompt_block_overrides,
        db_prompt_blocks=db_prompt_blocks,
    )
    dynamic_groups = merge_prompt_block_groups(
        route_prompt_blocks(
            runtime_db_prompt_blocks(db_prompt_blocks, prompt_config=prompt_config),
            ordered_block_ids=request.block_ids,
        ),
        dynamic_groups,
    )
    dynamic_runtime_sections = {
        "system": [name for _order, name, _content in sorted(dynamic_groups.system_blocks)],
        "user_prefix": [name for _order, name, _content in sorted(dynamic_groups.user_prefix_blocks)],
        "user_reminder": [name for _order, name, _content in sorted(dynamic_groups.user_reminder_blocks)],
    }
    dynamic_entries = sorted(
        (
            *(("system", *entry) for entry in dynamic_groups.system_blocks),
            *(("user_prefix", *entry) for entry in dynamic_groups.user_prefix_blocks),
            *(("user_reminder", *entry) for entry in dynamic_groups.user_reminder_blocks),
        ),
        key=lambda item: (item[1], item[2], item[0]),
    )
    if dynamic_entries:
        dynamic_sections = preview["dynamic_analysis"]["dynamic_sections"]
        preview["dynamic_analysis"]["runtime_sections"] = dynamic_runtime_sections
        existing_blocks = set(preview["blocks_used"])
        system_dynamic_parts: list[str] = []
        user_dynamic_parts: list[str] = []
        for placement, _order, block_name, content in dynamic_entries:
            dynamic_sections[block_name] = {"type": "dynamic"}
            if placement == "system":
                system_dynamic_parts.append(content)
            else:
                user_dynamic_parts.append(content)
            if block_name not in existing_blocks:
                preview["blocks_used"].append(block_name)
                existing_blocks.add(block_name)
        if system_dynamic_parts:
            preview["full_prompt"] = "\n\n".join([preview["full_prompt"], *system_dynamic_parts]).strip()
        preview["dynamic_analysis"]["summary"]["total_dynamic_sections"] = len(dynamic_sections)
        token_messages = [{"role": "system", "content": preview["full_prompt"]}]
        if user_dynamic_parts:
            token_messages.append({"role": "user", "content": "\n\n".join(user_dynamic_parts)})
        preview["estimated_tokens"] = await asyncio.to_thread(
            litellm.token_counter,
            model=DEFAULT_AGENT_LLM_MODEL,
            messages=token_messages,
        )
    return preview


async def _reset_config(
    config_key: str,
    agent_name: str,
    current_user: AuthenticatedPrincipal,
    *,
    role: Any = None,
    expected_revision: int,
) -> None:
    """Atomically import and freeze the tenant's current defaults."""
    prompt_config_service = await get_prompt_config_service()
    # Resolve defaults from all shared rows before replacing the agent's
    # snapshot; an agent-owned shadow must not hide its tenant baseline.
    rows = await load_db_prompt_blocks(None, include_disabled=True)
    shared_rows = [row for row in rows if row["owner_agent_id"] is None]
    catalog = await _prompt_catalog(agent_name, config_key, role=role, rows=shared_rows)
    defaults = _get_default_prompt_config(catalog, agent_name=agent_name)
    snapshot_blocks = prompt_block_snapshots(catalog, defaults["block_ids"])
    before_row = await prompt_config_service.get_tenant_prompt_config(agent_id=config_key)
    persisted = await prompt_config_service.reset_tenant_prompt_config(
        agent_id=config_key,
        agent_name=agent_name,
        role=role,
        default_block_ids=defaults["block_ids"],
        snapshot_blocks=snapshot_blocks,
        actor_user_id=current_user.user_id,
        expected_revision=expected_revision,
    )
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="agent.prompt_configuration.reset",
        resource_type="agent",
        resource_id=config_key,
        before=prompt_config_service.to_runtime_config(before_row) if before_row is not None else None,
        after=prompt_config_service.to_runtime_config(persisted),
    )


async def _save_and_persist(
    config_key: str,
    agent_name: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal,
    *,
    role: Any = None,
) -> PromptConfigurationResponse:
    catalog = await _prompt_catalog(agent_name, config_key, role=role)
    catalog_revision = prompt_catalog_revision(catalog)
    if request.expected_catalog_revision != catalog_revision:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "prompt_catalog_revision_conflict",
                "message": "Prompt catalog revision conflict",
                "catalog_revision": catalog_revision,
            },
        )
    prompt_config_service = await get_prompt_config_service()
    block_mutations = [mutation.model_dump(exclude_unset=True) for mutation in request.block_mutations]
    try:
        projected_config, projected_rows = await prompt_config_service.preview_tenant_prompt_state(
            agent_id=config_key,
            agent_name=agent_name,
            role=role,
            block_ids=request.block_ids,
            custom_instructions=None,
            block_mutations=block_mutations,
        )
    except (ValueError, PromptBlockContractError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"message": "Invalid prompt block mutation", "error": str(exc)},
        ) from exc
    projected_catalog = await _prompt_catalog(
        agent_name,
        config_key,
        role=role,
        rows=projected_rows,
    )
    try:
        project_prompt_block_ids(projected_catalog, projected_config["block_ids"])
    except (ValueError, PromptBlockContractError) as exc:
        # E.g. a queued reset removed a baseline-less agent-owned block that
        # block_ids still selects: a client-composition error, not a server
        # fault.
        raise HTTPException(
            status_code=400,
            detail={"message": "Invalid prompt composition", "error": str(exc)},
        ) from exc
    before_row = await prompt_config_service.get_tenant_prompt_config(agent_id=config_key)
    try:
        persisted_row = await prompt_config_service.publish_tenant_prompt_config(
            agent_id=config_key,
            agent_name=agent_name,
            role=role,
            block_ids=request.block_ids,
            custom_instructions=None,
            actor_user_id=current_user.user_id,
            expected_revision=request.expected_revision,
            block_mutations=block_mutations,
        )
        persisted = prompt_config_service.to_runtime_config(persisted_row)
    except (ValueError, PromptBlockContractError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"message": "Invalid prompt block mutation", "error": str(exc)},
        ) from exc
    except PromptConfigRevisionConflict as exc:
        raise _prompt_config_revision_conflict_response(exc, config_key) from exc
    changed = before_row is None or before_row.revision != persisted["revision"]
    if changed:
        logger.info(
            "Prompt configuration published",
            event="prompt_configuration.publish",
            data={
                "agent_id": config_key,
                "agent_name": agent_name,
                "user_id": current_user.user_id,
                "tenant_id": current_user.tenant_name,
                "revision": persisted["revision"],
                "mutated_block_ids": [mutation.block_id for mutation in request.block_mutations],
            },
        )
    if changed:
        await record_audit_event(
            tenant_name=current_user.tenant_name,
            actor_user_id=current_user.user_id,
            actor_principal_type=current_user.principal_type,
            action="agent.prompt_configuration.publish",
            resource_type="agent",
            resource_id=config_key,
            before=prompt_config_service.to_runtime_config(before_row) if before_row is not None else None,
            after={
                **persisted,
                "mutated_block_ids": [mutation.block_id for mutation in request.block_mutations],
            },
        )
    return PromptConfigurationResponse(
        agent_name=agent_name,
        block_ids=persisted["block_ids"],
        effective_block_ids=project_prompt_block_ids(projected_catalog, persisted["block_ids"]),
        last_updated=persisted["last_updated"],
        scope="tenant_default",
        configuration_source=persisted["configuration_source"],
        revision=persisted["revision"],
        catalog_revision=prompt_catalog_revision(projected_catalog),
    )


# =============================================================================
# AGENT ENDPOINTS
# =============================================================================


@router.get("/{id}/prompts/editor", response_model=PromptEditorStateResponse)
async def get_prompt_editor_state(
    id: str = Path(..., description="The agent ID"),
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Load Prompt Builder's catalog and configuration in one consistent read."""
    return await _load_editor_state(id)


@router.get("/{id}/prompts/blocks", response_model=PromptBlocksResponse)
async def get_prompt_blocks(
    id: str = Path(..., description="The agent ID"),
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Get available prompt blocks for an agent."""
    agent = await get_active_agent_catalog_entry(id)
    config_key = _resolve_agent_db_id(agent, id)
    blocks = await _prompt_catalog(agent.name, config_key, role=_role(agent))
    return _prompt_blocks_response(blocks, agent_name=agent.name)


@router.get("/prompts/block-defaults", response_model=PromptBlocksResponse)
async def get_prompt_block_defaults(
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Default prompt blocks + composition for an agent that does not exist yet.

    Lets the Prompt Builder render before a create call assigns an agent id.
    Defaults are invocation-neutral; runtime overlays own mode-specific guidance.
    """
    blocks = await _prompt_catalog(_PROSPECTIVE_AGENT_NAME, None, role=ExecutionType.SUB_AGENT.value)
    return _prompt_blocks_response(blocks, agent_name=_PROSPECTIVE_AGENT_NAME)


@router.get("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def get_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Get current prompt configuration for an agent."""
    agent = await get_active_agent_catalog_entry(id)
    config_key = _resolve_agent_db_id(agent, id)
    return await _load_config(config_key, agent.name, role=_role(agent))


@router.put("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_prompt_configuration(
    id: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Save prompt configuration for an agent."""
    agent = await get_active_agent_catalog_entry(id)
    config_key = _resolve_agent_db_id(agent, id)
    return await _save_and_persist(config_key, agent.name, request, current_user, role=_role(agent))


@router.delete("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    expected_revision: int = Query(ge=1),
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Reset agent prompt configuration to defaults."""
    agent = await get_active_agent_catalog_entry(id)
    config_key = _resolve_agent_db_id(agent, id)
    try:
        await _reset_config(
            config_key,
            agent.name,
            current_user,
            role=_role(agent),
            expected_revision=expected_revision,
        )
    except PromptConfigRevisionConflict as exc:
        raise _prompt_config_revision_conflict_response(exc, config_key) from exc
    logger.info(
        "Prompt configuration reset",
        event="prompt_configuration.reset",
        data={
            "agent_id": id,
            "agent_name": agent.name,
            "config_key": config_key,
            "tenant_id": current_user.tenant_name,
            "user_id": current_user.user_id,
        },
    )
    return await _load_config(config_key, agent.name, role=_role(agent))


@router.post("/{id}/prompts/preview")
async def get_prompt_preview(
    id: str,
    request: PromptConfigurationDraft,
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Generate prompt preview."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    set_agent_name(agent.name)
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    await agent.bind_runtime_artifact_types(RuntimeContext())
    set_tools(agent.resolve_selected_tool_names(None))
    return await _build_prompt_preview(agent.name, request, agent_id=config_key, role=_role(agent))


@router.post("/{id}/prompts/full-preview", response_model=SystemPromptPreviewResponse)
async def preview_system_prompt(
    request: SystemPromptPreviewRequest,
    id: str = Path(..., description="The agent ID"),
    http_request: Request = None,  # type: ignore[assignment]
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> SystemPromptPreviewResponse:
    agent = await get_agent_by_id(id)
    return await _preview_system_prompt_for_agent(
        request,
        id=id,
        agent=agent,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
    )


@router.post("/prompts/prospective-full-preview", response_model=SystemPromptPreviewResponse)
async def preview_prospective_system_prompt(
    request: ProspectiveSystemPromptPreviewRequest,
    http_request: Request = None,  # type: ignore[assignment]
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> SystemPromptPreviewResponse:
    """Preview a create draft without persisting or borrowing another agent."""
    draft_id = f"prospective:{uuid.uuid4()}"
    agent, context_blocks = await _build_draft_preview_agent(
        request, agent_id=draft_id, current_user=current_user, http_request=http_request
    )
    preview_request = SystemPromptPreviewRequest(
        invocation_mode=request.invocation_mode,
        prompt_config=request.prompt_config,
        message=request.message,
        client_timezone=request.client_timezone,
    )
    return await _preview_system_prompt_for_agent(
        preview_request,
        id=draft_id,
        agent=agent,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
        prospective_agent=request,
        prospective_context_blocks=context_blocks,
    )


async def _build_draft_preview_agent(
    definition: AgentPromptPreviewDefinition,
    *,
    agent_id: str,
    current_user: AuthenticatedPrincipal,
    saved_agent: Agent | None = None,
    http_request: Request | None = None,
) -> tuple[Agent, dict[str, str]]:
    """Render the editor definition without changing the saved or cached agent."""
    db = await get_database()
    preview_tool_ids = definition.tool_ids
    tool_rows = await ToolService.list_tools_by_ids(preview_tool_ids)
    skills = await list_skills(db=db, scope=definition.skill_ids) if definition.skill_ids else []
    artifacts = await list_artifacts(db=db, scope=definition.artifact_ids) if definition.artifact_ids else []
    requested_tool_ids = set(definition.tool_ids)
    hidden_requested_tool_ids = [
        tool.id for tool in tool_rows if tool.id in requested_tool_ids and not is_tool_exposed_in_catalog(tool.name)
    ]
    if hidden_requested_tool_ids:
        raise HTTPException(
            status_code=400,
            detail=f"Selected tool ids are unavailable: {', '.join(hidden_requested_tool_ids)}",
        )
    artifacts = [artifact for artifact in artifacts if is_artifact_exposed_in_catalog(artifact.name)]
    knowledge_bases = (
        await list_knowledge_bases(db=db, scope=definition.kb_ids, enforce_read_policy=True)
        if definition.kb_ids
        else []
    )
    visible_ids = set(await visible_knowledge_base_ids(http_request, current_user, [kb.id for kb in knowledge_bases]))
    knowledge_bases = [
        kb
        for kb in knowledge_bases
        if kb.id in visible_ids
        and runtime_principal_can_read_owner(current_user, kb.owner_scope)
        and runtime_resource_is_enabled(
            current_user,
            resource_type="knowledge_base",
            resource_name=kb.name,
            resource_id=kb.id,
        )
    ]
    selected_resources = (
        ("tool", preview_tool_ids, [tool.id for tool in tool_rows]),
        ("skill", definition.skill_ids, [skill.id for skill in skills]),
        ("artifact", definition.artifact_ids, [artifact.id for artifact in artifacts]),
        ("knowledge base", definition.kb_ids, [knowledge_base.id for knowledge_base in knowledge_bases]),
    )
    for label, requested_ids, available_ids in selected_resources:
        available_id_set = set(available_ids)
        missing_ids = [resource_id for resource_id in requested_ids if resource_id not in available_id_set]
        if missing_ids:
            raise HTTPException(
                status_code=400,
                detail=f"Selected {label} ids are unavailable: {', '.join(missing_ids)}",
            )

    from framework.services.runtime_resource_catalog import RuntimeResourceCatalog, runtime_resource_catalog

    resources = await runtime_resource_catalog(
        db=db,
        agent_id=agent_id,
        selected=RuntimeResourceCatalog(
            skills=skills, artifacts=artifacts, tool_names=frozenset(tool.name for tool in tool_rows)
        ),
    )
    skills, artifacts = resources.skills, resources.artifacts
    tool_rows = await ToolService.list_tools_by_names(sorted(resources.tool_names))
    if missing_tools := resources.tool_names - {tool.name for tool in tool_rows}:
        raise HTTPException(
            status_code=400, detail=f"Required tools are unavailable: {', '.join(sorted(missing_tools))}"
        )

    role = _role(saved_agent) if saved_agent is not None else definition.agent_type
    agent_type = SubAgent if role == "sub_agent" else Agent
    agent = agent_type(
        config=saved_agent.config if saved_agent is not None else None,
        name=definition.name,
        description=definition.description,
        is_system_agent=False,
        voice=definition.voice,
        style=definition.style,
        verbosity=definition.verbosity,
        retrieval_mode=definition.retrieval_mode,
        kb_retrieval_options=definition.kb_retrieval_options,
        memory_policy=definition.memory_policy,
    )
    agent._db_agent_id = agent_id
    if saved_agent is not None:
        agent.register_sub_agents(list(saved_agent.sub_agents.values()))
    agent.register_tools([tool_registry.get_tool(tool.name) or tool_runtime_from_data(tool) for tool in tool_rows])
    set_runtime_resources(
        RuntimeResourceCatalog(
            skills=skills,
            artifacts=[
                artifact
                for artifact in artifacts
                if runtime_resource_is_enabled(
                    current_user,
                    resource_type="artifact_type",
                    resource_name=artifact.name,
                    resource_id=artifact.id,
                )
            ],
            tool_names=resources.tool_names,
            unavailable_tool_names=resources.unavailable_tool_names,
        )
    )
    available_tool_names = frozenset(agent.resolve_selected_tool_names(None))
    prospective_context_blocks: dict[str, str] = {}
    if skills and "load_skill" in available_tool_names:
        available_skills = filter_skills_for_runtime(skills, available_tool_names)
        if available_skills:
            prospective_context_blocks["available_skills"] = wrap_prompt_block(
                "available_skills", render_skill_catalog(available_skills)
            )
    if artifacts:
        with contextlib.suppress(PromptBlockEmpty):
            prospective_context_blocks["available_artifacts"] = wrap_prompt_block(
                "available_artifacts", render_artifact_catalog(artifacts)
            )
    if knowledge_bases:
        prospective_context_blocks["available_knowledge_bases"] = wrap_prompt_block(
            "available_knowledge_bases",
            render_knowledge_base_catalog(
                knowledge_bases,
                include_doc_access={"retrieval", "read_kb_document"}.issubset(available_tool_names),
            ),
        )
    return agent, prospective_context_blocks


async def _preview_system_prompt_for_agent(
    request: SystemPromptPreviewRequest,
    *,
    id: str,
    agent: Agent,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    http_request: Request | None = None,
    prospective_agent: AgentPromptPreviewDefinition | None = None,
    prospective_context_blocks: dict[str, str] | None = None,
) -> SystemPromptPreviewResponse:
    """
    Preview the outbound LLM messages for an agent request.
    """
    try:
        if request.agent_draft is not None:
            agent, prospective_context_blocks = await _build_draft_preview_agent(
                request.agent_draft,
                agent_id=_resolve_agent_db_id(agent, id),
                current_user=current_user,
                saved_agent=agent,
                http_request=http_request,
            )
        preview_definition = prospective_agent or request.agent_draft
        set_resolved_request_tool_context(
            current_user=current_user,
            credentials=credentials,
            is_tenant_admin=True,
        )
        await bind_knowledge_base_scope_authority(http_request, current_user)
        user_settings = await _load_user_settings(current_user.user_id)
        settings_service = await get_settings_service()
        user_timezone = await settings_service.resolve_user_timezone(
            current_user.user_id,
            client_timezone=request.client_timezone,
            user_settings=user_settings,
        )
        request.memory_policy = resolve_memory_policy(
            request.memory_policy,
            agent.config.memory_policy,
            memory_enabled=user_settings["capabilities"]["memoryEnabled"],
        )

        personalization_data = _extract_personalization(user_settings)
        set_personalization(personalization_data if request.invocation_mode is AgentInvocationMode.DIRECT else None)
        set_memory_policy(request.memory_policy.model_dump() if request.memory_policy else None)

        # Bind agent_id so available_<r>s blocks resolve their junction grants
        # during the gather() below; without it the catalog comes back empty.
        if agent._db_agent_id:
            set_agent_id(agent._db_agent_id)
        set_agent_name(agent.name)
        retrieval_mode = resolve_retrieval_mode(agent.config.retrieval_mode, None)
        # Bind the agent's artifact and tool catalogs so gated blocks render
        # exactly as the live prompt does. A draft preview bound its prospective
        # artifact selection while building the draft agent.
        if preview_definition is None:
            await agent.bind_runtime_artifact_types(RuntimeContext(artifacts=request.artifacts))
        set_tools(agent.resolve_selected_tool_names(None))
        agent_db_id = _resolve_agent_db_id(agent, id)

        if preview_definition is not None:
            allowed_kb_ids = [
                kb_id
                for kb_id in preview_definition.kb_ids
                if runtime_resource_is_enabled(
                    current_user,
                    resource_type="knowledge_base",
                    resource_name=kb_id,
                    resource_id=kb_id,
                )
            ]
            set_skills(preview_definition.skill_ids)
            set_artifacts(preview_definition.artifact_ids)
            set_knowledge_bases(allowed_kb_ids)
        else:
            allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
                agent_db_id=agent._db_agent_id,
                agent_name=agent.name,
                requested_kb_ids=request.knowledge_bases,
                current_user=current_user,
                http_request=http_request,
                resolve_default_catalog=retrieval_mode != "tool_calls",
            )

            if request.skills is not None:
                set_skills(request.skills)
            if request.artifacts is not None:
                set_artifacts(request.artifacts)
            if allowed_kb_ids is not None:
                set_knowledge_bases(allowed_kb_ids)

        async def _resolve_context_refs() -> ContextRefResolution:
            if not request.context_refs:
                return ContextRefResolution([], [])
            try:
                return await resolve_entities(request.context_refs, db=await get_database())
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Context reference resolution failed for preview: {exc}")
                return ContextRefResolution([], [])

        async def _search_kb() -> dict[str, Any] | None:
            if retrieval_mode == "tool_calls" or not allowed_kb_ids or not request.message:
                return None
            try:
                search_params = resolve_agent_retrieval_options(
                    agent.config.kb_retrieval_options, None
                ).to_search_params(
                    query=request.message,
                    default_top_k=DEFAULT_RETRIEVAL_TOP_K,
                    default_search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    default_similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    fallback_enable_query_rewrite=False,
                )
                search_result = await search_knowledge_bases_by_ids(
                    kb_ids=allowed_kb_ids,
                    params=search_params,
                    limit=search_params.top_k,
                )
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Knowledge base search failed for preview: {exc}")
                return None
            if search_result.get("results") and search_result["total_results"] > 0:
                return search_result
            return None

        prompt_configs = {} if request.prompt_config is not None else await _load_prompt_configs(current_user.user_id)
        prompt_config = prompt_configs.get(agent_db_id) if isinstance(prompt_configs, dict) else None
        is_saved_prompt_config = (
            request.prompt_config is None and isinstance(prompt_config, dict) and "block_ids" in prompt_config
        )
        draft_db_prompt_blocks: list[dict[str, Any]] | None = None
        if request.prompt_config is not None:
            prompt_config_service = await get_prompt_config_service()
            try:
                prompt_config, draft_db_prompt_blocks = await prompt_config_service.preview_tenant_prompt_state(
                    agent_id=agent_db_id,
                    agent_name=agent.name,
                    role=_role(agent),
                    block_ids=request.prompt_config.block_ids,
                    custom_instructions=None,
                    block_mutations=[
                        mutation.model_dump(exclude_unset=True) for mutation in request.prompt_config.block_mutations
                    ],
                )
            except (ValueError, PromptBlockContractError) as exc:
                raise HTTPException(
                    status_code=400,
                    detail={"message": "Invalid prompt block mutation", "error": str(exc)},
                ) from exc
            prompt_configs = {**prompt_configs, agent_db_id: prompt_config}

        file_contents_task = asyncio.create_task(
            gather_authorized_attachment_contents(request.attachment_ids, current_user)
        )
        context_refs_task = asyncio.create_task(_resolve_context_refs())
        kb_results_task = asyncio.create_task(_search_kb())
        # Disabled recall types are not scheduled.
        memory_policy = request.memory_policy
        archival_recall_task = (
            asyncio.create_task(
                auto_recall_archival_memory(
                    memory_policy=memory_policy,
                    user_id=current_user.user_id,
                    message=request.message,
                    agent_id=agent_db_id,
                    timeout_sec=_PREVIEW_ARCHIVAL_RECALL_TIMEOUT,
                    label="prompt_preview archival_recall",
                )
            )
            if memory_policy is not None and memory_policy.archival_auto_recall
            else None
        )
        conversation_recall_task = (
            asyncio.create_task(
                auto_recall_conversations(
                    memory_policy=memory_policy,
                    user_id=current_user.user_id,
                    agent_id=agent_db_id,
                    query=request.message or "",
                    timeout_sec=_PREVIEW_CONVERSATION_RECALL_TIMEOUT,
                    label="prompt_preview conversation_recall",
                )
            )
            if memory_policy is not None and memory_policy.conversation_auto_recall
            else None
        )
        user_profile_task = asyncio.create_task(_fetch_user_profile())

        # Skipped recalls are absent from the gather; their results are read back
        # from the task handles (below), defaulting to ``None`` when not scheduled.
        recall_tasks = [task for task in (archival_recall_task, conversation_recall_task) if task is not None]

        async def _build_preview_prompt_blocks() -> tuple[dict[str, str], list[dict[str, Any]]]:
            try:
                return await build_registered_prompt_blocks(
                    agent.name,
                    owner_agent_id=agent_db_id,
                    role=_role(agent),
                    registry=prompt_block_registry,
                    prompt_config=prompt_config if isinstance(prompt_config, dict) else None,
                    db_prompt_blocks=draft_db_prompt_blocks,
                    exclude_names=_RESOURCE_CATALOG_BLOCK_NAMES if prospective_context_blocks is not None else (),
                    user_timezone=user_timezone,
                )
            except ValueError as exc:
                if not is_saved_prompt_config:
                    raise
                logger.warning(
                    "Prompt preview rejected an invalid saved prompt composition for agent %s: %s",
                    id,
                    exc,
                )
                raise _saved_prompt_configuration_invalid_response(exc) from exc

        preview_results = await asyncio.gather(
            cast(Awaitable[Any], file_contents_task),
            cast(Awaitable[Any], context_refs_task),
            cast(Awaitable[Any], kb_results_task),
            cast(Awaitable[Any], _build_preview_prompt_blocks()),
            cast(Awaitable[Any], user_profile_task),
            *(cast(Awaitable[Any], task) for task in recall_tasks),
        )
        file_contents = cast(list[dict[str, Any]], preview_results[0])
        context_resolution = cast(ContextRefResolution, preview_results[1])
        all_entities = context_resolution.entities
        kb_results = cast(dict[str, Any] | None, preview_results[2])
        context_blocks_snapshot, db_prompt_blocks = cast(
            tuple[dict[str, str], list[dict[str, Any]]],
            preview_results[3],
        )
        if prospective_context_blocks is not None:
            for name in _RESOURCE_CATALOG_BLOCK_NAMES:
                context_blocks_snapshot.pop(name, None)
            context_blocks_snapshot.update(prospective_context_blocks)
        preview_catalog = await _prompt_catalog(
            agent.name,
            agent_db_id,
            role=_role(agent),
            rows=draft_db_prompt_blocks if draft_db_prompt_blocks is not None else db_prompt_blocks,
        )
        try:
            effective_block_ids = project_prompt_block_ids(
                preview_catalog,
                prompt_config.get("block_ids", []) if isinstance(prompt_config, dict) else [],
            )
        except ValueError as exc:
            if is_saved_prompt_config:
                logger.warning(
                    "Prompt preview rejected an invalid saved prompt composition for agent %s: %s",
                    id,
                    exc,
                )
                raise _saved_prompt_configuration_invalid_response(exc) from exc
            raise HTTPException(
                status_code=400,
                detail={"message": "Invalid prompt composition", "error": str(exc)},
            ) from exc
        user_profile = cast(RequestUserProfile | None, preview_results[4])
        archival_recall_matches = (
            cast(list[ArchivalRecallMatch] | None, archival_recall_task.result())
            if archival_recall_task is not None
            else None
        )
        conversation_recall_matches = (
            cast(list[ConversationRecallMatch] | None, conversation_recall_task.result())
            if conversation_recall_task is not None
            else None
        )

        if request.attachment_ids and not file_contents:
            raise HTTPException(status_code=400, detail="No valid attachments found")

        message_text = request.message or ""
        model = request.model

        has_images = any(is_ready_vision_file(content) for content in file_contents)
        if has_images and (not model or not supports_vision(model)):
            model = DEFAULT_VISION_MODEL

        llm_input = message_text
        if kb_results or file_contents or all_entities or context_resolution.unavailable:
            packed = build_llm_input_with_context_tags(
                message=llm_input,
                kb_results=kb_results,
                max_kb_results_per_kb=agent.config.kb_retrieval_options.context_chunk_limit,
                file_contents=file_contents,
                entities=all_entities,
                unavailable=context_resolution.unavailable,
            )
            llm_input = packed.llm_input

        if request.memory_policy is not None and conversation_recall_matches:
            conversation_recall_body = await format_conversation_recall_best_effort(
                conversation_recall_matches,
                max_total_chars=request.memory_policy.conversation_max_chars,
                max_matches=request.memory_policy.conversation_limit,
                timeout_sec=_PREVIEW_FORMAT_CONVERSATION_RECALL_TIMEOUT,
                label="prompt_preview format_conversation_recall",
            )
        else:
            conversation_recall_body = None

        memory_prompt_reminders: list[str] = []
        # Prompt previews render recall context but do not persist turn metadata.
        _add_memory_recall_to_turn(
            archival_recall_matches,
            conversation_recall_body,
            memory_prompt_reminders,
            None,
            recall_owner_user_id=current_user.user_id,
        )

        user_message_content: Any | None = build_user_content(
            enriched_text=llm_input,
            file_contents=file_contents,
            model=model,
            image_detail=request.image_detail,
            has_images=has_images,
        )

        settings_service.capture_client_timezone(
            current_user.user_id,
            client_timezone=request.client_timezone,
            user_settings=user_settings,
        )
        request_context = _build_request_context(
            current_user=current_user,
            user_settings=user_settings,
            user_timezone=user_timezone,
            user_profile=user_profile,
            prompt_configs=prompt_configs,
            session_context=request.session_context,
        )
        request_context.agent_invocation_mode = request.invocation_mode
        request_context.retrieval_mode = retrieval_mode
        if request.memory_policy:
            request_context.set_memory_policy(request.memory_policy.model_dump())
        prompt_block_overrides = render_prompt_block_templates(
            registered_prompt_block_overrides(db_prompt_blocks),
            agent_name=agent.name,
            request_context=request_context,
        )
        for block_name, override in prompt_block_overrides.items():
            if override.get("type") == "dynamic" and isinstance(override.get("content"), str):
                context_blocks_snapshot[block_name] = override["content"]
        rendered_content_by_id = dict(context_blocks_snapshot)
        if prompt_block_overrides:
            request_context.set_prompt_block_overrides(prompt_block_overrides)
        request_context.set_db_prompt_block_rows(db_prompt_blocks)
        prompt_block_payloads = runtime_db_prompt_blocks(
            db_prompt_blocks,
            prompt_config=prompt_config if isinstance(prompt_config, dict) else None,
        )
        render_runtime_prompt_block_bodies(
            prompt_block_payloads,
            rendered_overrides=prompt_block_overrides,
            agent_name=agent.name,
            request_context=request_context,
        )
        for prompt_block_payload in prompt_block_payloads:
            if isinstance(prompt_block_payload.get("body"), str):
                rendered_content_by_id[prompt_block_payload["name"]] = prompt_block_payload["body"]
        if request.prompt_blocks:
            prompt_block_payloads.extend(
                await prompt_block_payloads_for_principal(request.prompt_blocks, current_principal=current_user)
            )
        runtime_prompt_groups = route_prompt_blocks(
            prompt_block_payloads,
            ordered_block_ids=(prompt_config.get("block_ids") if isinstance(prompt_config, dict) else None),
        )
        registered_prompt_groups = route_configured_registered_prompt_blocks(
            context_blocks_snapshot,
            agent_name=agent.name,
            role=_role(agent),
            prompt_config=prompt_config if isinstance(prompt_config, dict) else None,
            prompt_block_overrides=prompt_block_overrides,
            db_prompt_blocks=db_prompt_blocks,
        )
        if memory_prompt_reminders:
            runtime_prompt_groups.add_reminders(memory_prompt_reminders, name_prefix="memory_reminder")
        add_prompt_block_groups_to_request_context(request_context, runtime_prompt_groups, registered_prompt_groups)
        request_context.set_context_snapshots(build_context_snapshot_map(agent, id, context_blocks_snapshot))

        messages = agent._build_system_messages(request_context=request_context)
        messages.append({"role": "user", "content": user_message_content})
        messages = agent._inject_runtime_context_into_messages(
            messages=messages,
            request_context=request_context,
        )

        system_prompt = "\n\n".join(
            message.get("content", "")
            for message in messages
            if isinstance(message, dict)
            and (message.get("role") == "system" or getattr(message.get("role"), "value", None) == "system")
        ).strip()
        estimated_tokens = await asyncio.to_thread(
            litellm.token_counter, model=DEFAULT_AGENT_LLM_MODEL, messages=messages
        )

        db_rows_by_name = {block["name"]: block for block in db_prompt_blocks}
        rendered_blocks: list[dict[str, str]] = []
        for block_id in effective_block_ids:
            override = prompt_block_overrides.get(block_id)
            body: str | None = (
                override.get("content")
                if isinstance(override, dict) and isinstance(override.get("content"), str)
                else rendered_content_by_id.get(block_id)
            )
            if body is None:
                row = db_rows_by_name.get(block_id)
                if row is not None and isinstance(row.get("body"), str):
                    body = row["body"]
            if body is None:
                registration = prompt_block_registry.get_block(block_id)
                if registration is not None and isinstance(registration.content, str):
                    body = registration.content
            if body is not None:
                rendered_blocks.append({"block_id": block_id, "body": body})

        preview_catalog_by_id = {item.id: item for item in preview_catalog}
        return SystemPromptPreviewResponse(
            system_prompt=system_prompt,
            messages=messages,
            tokens_estimated=estimated_tokens,
            assigned_blocks=[
                {"block_id": block_id, "label": preview_catalog_by_id[block_id].label}
                for block_id in effective_block_ids
            ],
            rendered_blocks=rendered_blocks,
            invocation_mode=request.invocation_mode,
            unavailable_sections=[],
        )

    except (HTTPException, PromptConfigReadTimeout):
        raise
    except Exception as exc:  # noqa: BLE001 - preview failures should be logged and shaped consistently.
        logger.error(f"Error previewing system prompt for agent {id}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to preview system prompt") from exc


@router.post("/{id}/prompts/validate")
async def validate_prompt_config(
    id: str,
    request: PromptConfigurationDraft,
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Validate prompt configuration."""
    agent = await get_active_agent_catalog_entry(id)
    config_key = _resolve_agent_db_id(agent, id)
    prompt_block_overrides = await _load_prompt_block_overrides(agent.name, config_key)
    return validate_prompt_configuration(
        agent.name,
        {
            "block_ids": request.block_ids,
            "role": _role(agent),
            "prompt_block_overrides": prompt_block_overrides,
        },
    )


@router.get("/{id}/prompts/blocks/{block_id}")
async def get_prompt_block_details(
    id: str,
    block_id: str,
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Get detailed information about a specific prompt block."""
    agent = await get_active_agent_catalog_entry(id)
    config_key = _resolve_agent_db_id(agent, id)
    catalog = await _prompt_catalog(agent.name, config_key, role=_role(agent))
    details = next((item for item in catalog if item.id == block_id), None)
    if details is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
    return details.model_dump(mode="json")


# =============================================================================
# SUB-AGENT ENDPOINTS
# =============================================================================


async def _require_prompt_sub_agent(parent_id: str, subagent_id: str) -> Agent:
    """Resolve an admin prompt target without requiring a delegation assignment.

    Keep runtime lookup for assigned children. The admin-only prompt routes may
    also manage parentless agents, using the same ownership check as agent config.
    Runtime delegation itself continues to require an active relationship.
    """
    parent = await get_agent_by_id(parent_id)
    try:
        return await require_sub_agent(parent, subagent_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        try:
            await SubAgentService.require_sub_agent(parent_id, subagent_id, allow_unassigned=True)
        except LookupError:
            raise exc from None
        return await get_agent_by_id(subagent_id)


@router.get("/{id}/subagents/{subagent_id}/prompts/editor", response_model=PromptEditorStateResponse)
async def get_subagent_prompt_editor_state(
    id: str,
    subagent_id: str,
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Load a permitted sub-agent's Prompt Builder state without runtime hydration."""
    return await _load_editor_state(subagent_id, parent_id=id)


@router.get(
    "/{id}/subagents/{subagent_id}/prompts/blocks",
    response_model=PromptBlocksResponse,
)
async def get_subagent_prompt_blocks(
    id: str,
    subagent_id: str,
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Get available prompt blocks for a sub-agent."""
    sub_agent = await get_active_sub_agent_catalog_entry(id, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    blocks = await _prompt_catalog(sub_agent.name, config_key, role=_role(sub_agent))
    return _prompt_blocks_response(blocks, agent_name=sub_agent.name)


@router.get("/{id}/subagents/{subagent_id}/prompts/blocks/{block_id}")
async def get_subagent_prompt_block_details(
    id: str,
    subagent_id: str,
    block_id: str,
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Get detailed information about a specific prompt block for a sub-agent."""
    sub_agent = await get_active_sub_agent_catalog_entry(id, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    catalog = await _prompt_catalog(sub_agent.name, config_key, role=_role(sub_agent))
    details = next((item for item in catalog if item.id == block_id), None)
    if details is None:
        raise HTTPException(
            status_code=404,
            detail=f"Block '{block_id}' not found for sub-agent '{sub_agent.name}'",
        )
    return details.model_dump(mode="json")


@router.get(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def get_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Get current prompt configuration for a sub-agent."""
    sub_agent = await get_active_sub_agent_catalog_entry(id, subagent_id)
    config_agent_id = _resolve_agent_db_id(sub_agent, subagent_id)
    return await _load_config(config_agent_id, sub_agent.name, role=_role(sub_agent))


@router.put(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def save_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Save prompt configuration for a sub-agent."""
    sub_agent = await get_active_sub_agent_catalog_entry(id, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    return await _save_and_persist(config_key, sub_agent.name, request, current_user, role=_role(sub_agent))


@router.delete(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def reset_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    expected_revision: int = Query(ge=1),
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Reset sub-agent prompt configuration to defaults."""
    sub_agent = await get_active_sub_agent_catalog_entry(id, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    try:
        await _reset_config(
            config_key,
            sub_agent.name,
            current_user,
            role=_role(sub_agent),
            expected_revision=expected_revision,
        )
    except PromptConfigRevisionConflict as exc:
        raise _prompt_config_revision_conflict_response(exc, config_key) from exc
    return await _load_config(config_key, sub_agent.name, role=_role(sub_agent))


@router.post("/{id}/subagents/{subagent_id}/prompts/preview")
async def get_subagent_prompt_preview(
    id: str,
    subagent_id: str,
    request: PromptConfigurationDraft,
    _current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
):
    """Generate prompt preview for a sub-agent."""
    sub_agent = await _require_prompt_sub_agent(id, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    set_agent_name(sub_agent.name)
    if sub_agent_id := getattr(sub_agent, "_db_agent_id", None):
        set_agent_id(sub_agent_id)
    await sub_agent.bind_runtime_artifact_types(RuntimeContext())
    set_tools(sub_agent.resolve_selected_tool_names(None))
    return await _build_prompt_preview(
        sub_agent.name,
        request,
        agent_id=config_key,
        role=_role(sub_agent),
    )


@router.post(
    "/{id}/subagents/{subagent_id}/prompts/full-preview",
    response_model=SystemPromptPreviewResponse,
)
async def preview_subagent_system_prompt(
    request: SystemPromptPreviewRequest,
    id: str,
    subagent_id: str,
    http_request: Request = None,  # type: ignore[assignment]
    current_user: AuthenticatedPrincipal = Depends(_require_scoped_prompt_admin),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> SystemPromptPreviewResponse:
    sub_agent = await _require_prompt_sub_agent(id, subagent_id)
    return await _preview_system_prompt_for_agent(
        request,
        id=subagent_id,
        agent=sub_agent,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
    )
