"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

import asyncio
from typing import Any, Awaitable, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
import litellm
from sqlalchemy.exc import IntegrityError

from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.endpoints.shared import (
    PromptBlockCatalogItem,
    PromptBlocksResponse,
    PromptConfigurationDraft,
    PromptConfigurationRequest,
    PromptConfigurationResponse,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
    _inject_memory_reminders,
    _resolve_agent_db_id,
    get_agent_by_id,
    get_agent_registry,
    invalidate_runtime_caches_after_commit,
    logger,
    prompt_block_payloads_for_principal,
    recall_archival_for_memory_policy,
    recall_conversations_for_memory_policy,
    require_sub_agent,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
)
from framework.agents.agent import Agent
from framework.context.entity_resolvers import resolve_entities
from framework.context.tool_context import (
    set_agent_id,
    set_agent_name,
    set_artifacts,
    set_knowledge_bases,
    set_memory_policy,
    set_personalization,
    set_skills,
    set_tools,
)
from framework.database.base import ConversationRecallMatch
from framework.execution.attachments import build_user_content
from framework.execution.request_preparation import (
    _build_request_context,
    _extract_personalization,
    _fetch_user_profile,
    _load_prompt_configs,
    _load_user_settings,
)
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from framework.knowledge.search_models import SearchParams
from framework.prompts.agent_targets import validate_agent_execution_role
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.builder import (
    build_prompt_preview as build_static_prompt_preview,
    validate_prompt_configuration,
)
from framework.prompts.catalog import (
    build_prompt_block_catalog,
    project_prompt_block_ids,
    prompt_catalog_revision,
)
from framework.prompts.configuration import validate_prompt_block_ids
from framework.prompts.context_aggregation import build_llm_input_with_context_tags
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import (
    build_registered_prompt_blocks,
    filter_db_prompt_blocks_for_agent,
    load_db_prompt_blocks,
    registered_prompt_block_overrides,
    runtime_db_prompt_blocks,
)
from framework.prompts.errors import PromptBlockContractError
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
from framework.services.prompt_authority_service import (
    PromptAuthorityService,
    PromptAuthorityTransitionError,
    effective_legacy_custom_instructions,
)
from framework.services.prompt_config_service import PromptConfigRevisionConflict, get_prompt_config_service
from framework.vision import get_default_vision_model, supports_vision_model
from framework.vision.message_formatter import is_vision_file
from tools.conversations._render import format_conversation_recall_best_effort

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["prompt-configuration"],
)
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


async def _require_blocks_prompt_authority(agent: Agent, config_key: str, *, subagent: bool = False) -> None:
    authority = agent.config.prompt_authority
    if authority == "blocks":
        return
    prompt_config_service = await get_prompt_config_service()
    tenant_config = await prompt_config_service.get_tenant_prompt_config(agent_id=config_key)
    effective_custom = effective_legacy_custom_instructions(
        agent_custom_instructions=agent.config.custom_instructions,
        tenant_config_custom_instructions=tenant_config.custom_instructions if tenant_config is not None else None,
    )
    base_path = "/api/v1/agent/{id}/subagents/{subagent_id}/prompts" if subagent else "/api/v1/agent/{id}/prompts"
    raise HTTPException(
        status_code=409,
        detail={
            "code": "prompt_builder_legacy_authority",
            "message": "Prompt Builder is unavailable until this agent's legacy prompt is imported.",
            "prompt_authority": authority,
            "legacy_fields": {
                "system_prompt": agent.config.system_prompt is not None,
                "custom_instructions": effective_custom is not None,
            },
            "import": {
                "method": "POST",
                "path": f"{base_path}/import-legacy",
                "preview_path": f"{base_path}/import-legacy/status",
            },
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


def _role(agent: Agent) -> str | None:
    return validate_agent_execution_role(agent.role)


async def _prompt_catalog(
    agent_name: str,
    agent_id: str,
    *,
    role: Any = None,
    rows: list[dict[str, Any]] | None = None,
) -> list[PromptBlockCatalogItem]:
    if rows is None:
        rows = await load_db_prompt_blocks(None, include_disabled=True)
    # Shared-name knowledge must come from the unfiltered rows: per-agent
    # filtering drops shared rows hidden behind agent-owned shadows.
    shared_block_names = frozenset(row["name"] for row in rows if row.get("owner_agent_id") is None)
    rows = filter_db_prompt_blocks_for_agent(
        rows,
        agent_name,
        owner_agent_id=agent_id,
        include_disabled=True,
    )
    overrides = registered_prompt_block_overrides(rows)
    return build_prompt_block_catalog(
        agent_name=agent_name,
        role=role,
        prompt_block_overrides=overrides,
        db_prompt_blocks=rows,
        shared_block_names=shared_block_names,
    )


def _get_default_prompt_config(catalog: list[PromptBlockCatalogItem]) -> dict[str, list[str]]:
    """Get configurable defaults in canonical cross-lane slot order.

    The catalog must be built with the tenant's DB rows so unregistered
    tenant blocks (including dynamic template blocks) enter the defaults.
    """
    return {"block_ids": [item.id for item in catalog if item.enabled and item.capabilities.can_remove]}


def _reconcile_saved_prompt_config(
    saved: dict[str, Any],
    *,
    catalog: list[PromptBlockCatalogItem],
) -> dict[str, Any]:
    """Validate saved composition against the current catalog without filtering it."""
    block_ids = validate_prompt_block_ids(saved.get("block_ids"), field_name="block_ids")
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
        "custom_instructions": saved.get("custom_instructions"),
        "last_updated": saved.get("last_updated"),
        "configuration_source": saved.get("configuration_source"),
        "revision": saved.get("revision"),
    }


async def _load_config(
    config_key: str,
    agent_name: str,
    *,
    role: Any = None,
) -> PromptConfigurationResponse:
    """Load prompt config from prompt config service; fall back to defaults."""
    prompt_config_service = await get_prompt_config_service()
    saved_row = await prompt_config_service.get_tenant_prompt_config(agent_id=config_key)
    catalog = await _prompt_catalog(agent_name, config_key, role=role)
    catalog_revision = prompt_catalog_revision(catalog)
    if saved_row is None:
        defaults = _get_default_prompt_config(catalog)
        return PromptConfigurationResponse(
            agent_name=agent_name,
            block_ids=defaults["block_ids"],
            effective_block_ids=project_prompt_block_ids(catalog, defaults["block_ids"]),
            last_updated=None,
            scope="defaults",
            configuration_source="builtin_default",
            revision=None,
            catalog_revision=catalog_revision,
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


async def _persist_config(
    config_key: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal,
) -> dict[str, Any]:
    """Publish the tenant-default prompt config row for an agent."""
    prompt_config_service = await get_prompt_config_service()
    persisted = await prompt_config_service.publish_tenant_prompt_config(
        agent_id=config_key,
        block_ids=request.block_ids,
        custom_instructions=None,
        actor_user_id=current_user.user_id,
        expected_revision=request.expected_revision,
        block_mutations=[mutation.model_dump(exclude_unset=True) for mutation in request.block_mutations],
    )
    return {
        "block_ids": list(persisted.block_ids),
        "custom_instructions": persisted.custom_instructions,
        "last_updated": persisted.updated_at.isoformat(),
        "configuration_source": persisted.configuration_source,
        "revision": persisted.revision,
    }


async def _build_prompt_preview(
    agent_name: str,
    request: PromptConfigurationDraft,
    *,
    agent_id: str,
    role: Any = None,
) -> dict[str, Any]:
    """Build the lightweight prompt-builder preview for root agents and sub-agents."""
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
        custom_instructions=None,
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
    expected_revision: int | None,
) -> None:
    """Atomically restore the code-owned tenant defaults."""
    prompt_config_service = await get_prompt_config_service()
    # Reset deactivates every agent-owned row in the same publish, so the
    # default composition is computed from the post-reset catalog: shared
    # rows only, with any agent-owned shadows excluded.
    rows = await _load_prompt_block_rows(agent_name, config_key)
    shared_rows = [row for row in rows if row["owner_agent_id"] is None]
    catalog = await _prompt_catalog(agent_name, config_key, role=role, rows=shared_rows)
    defaults = _get_default_prompt_config(catalog)
    before_row = await prompt_config_service.get_tenant_prompt_config(agent_id=config_key)
    persisted = await prompt_config_service.reset_tenant_prompt_config(
        agent_id=config_key,
        default_block_ids=defaults["block_ids"],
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
    try:
        projected_config, projected_rows = await prompt_config_service.preview_tenant_prompt_state(
            agent_id=config_key,
            block_ids=request.block_ids,
            custom_instructions=None,
            block_mutations=[mutation.model_dump(exclude_unset=True) for mutation in request.block_mutations],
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
        persisted = await _persist_config(config_key, request, current_user)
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
        last_updated=persisted.get("last_updated"),
        scope="tenant_default",
        configuration_source=persisted["configuration_source"],
        revision=persisted["revision"],
        catalog_revision=prompt_catalog_revision(projected_catalog),
    )


async def _import_legacy_prompt(
    agent: Agent,
    config_key: str,
    current_user: AuthenticatedPrincipal,
) -> dict[str, Any]:
    """Run the legacy import for one agent: transition, audit, cache refresh."""
    try:
        before = await PromptAuthorityService.get_status(config_key)
        result = await PromptAuthorityService.import_legacy(
            config_key,
            actor_user_id=current_user.user_id,
            role=_role(agent),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PromptAuthorityTransitionError, PromptBlockContractError) as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "prompt_legacy_import_conflict", "message": str(exc)},
        ) from exc
    except IntegrityError as exc:
        # A concurrent import committed the agent-owned legacy blocks first; the
        # name/origin_key uniqueness guard fires here for the losing writer.
        raise HTTPException(
            status_code=409,
            detail={
                "code": "prompt_legacy_import_conflict",
                "message": "The legacy prompt was imported concurrently. Reload to see the imported blocks.",
            },
        ) from exc
    if before["prompt_authority"] != result["prompt_authority"]:
        # The import rewrote the agents row (authority + cleared legacy
        # fields); refresh the runtime registry so live agents see it.
        await invalidate_runtime_caches_after_commit(
            config_key,
            tools=False,
            operation="legacy prompt import",
            tool_state=tool_registry,
            registry_factory=get_agent_registry,
        )
        await record_audit_event(
            tenant_name=current_user.tenant_name,
            actor_user_id=current_user.user_id,
            actor_principal_type=current_user.principal_type,
            action="agent.prompt_authority.import_legacy",
            resource_type="agent",
            resource_id=config_key,
            before=before,
            after=result,
        )
    return result


# =============================================================================
# AGENT ENDPOINTS
# =============================================================================


@router.get("/{id}/prompts/import-legacy/status")
async def get_legacy_prompt_import_status(
    id: str = Path(..., description="The agent ID"),
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
) -> dict[str, Any]:
    """Return explicit legacy prompt fields and archived-config disposition."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    try:
        return await PromptAuthorityService.get_status(config_key)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{id}/prompts/import-legacy")
async def import_legacy_prompt_authority(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
) -> dict[str, Any]:
    """Atomically materialize legacy prompt fields and enter blocks authority."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    return await _import_legacy_prompt(agent, config_key, current_user)


@router.get("/{id}/prompts/blocks", response_model=PromptBlocksResponse)
async def get_prompt_blocks(
    id: str = Path(..., description="The agent ID"),
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Get available prompt blocks for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _require_blocks_prompt_authority(agent, config_key)
    blocks = await _prompt_catalog(agent.name, config_key, role=_role(agent))
    categories = sorted({block.category for block in blocks})
    defaults = _get_default_prompt_config(blocks)

    return PromptBlocksResponse(
        blocks=blocks,
        block_ids=defaults["block_ids"],
        available_categories=categories,
        catalog_revision=prompt_catalog_revision(blocks),
        available_inputs=list(USER_PROMPT_TEMPLATE_INPUTS),
    )


@router.get("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def get_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Get current prompt configuration for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _require_blocks_prompt_authority(agent, config_key)
    return await _load_config(config_key, agent.name, role=_role(agent))


@router.put("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_prompt_configuration(
    id: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Save prompt configuration for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _require_blocks_prompt_authority(agent, config_key)
    return await _save_and_persist(config_key, agent.name, request, current_user, role=_role(agent))


@router.delete("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    expected_revision: int | None = Query(default=None, ge=1, strict=True),
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Reset agent prompt configuration to defaults."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _require_blocks_prompt_authority(agent, config_key)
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
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Generate prompt preview."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _require_blocks_prompt_authority(agent, config_key)
    set_agent_name(agent.name)
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    set_tools(agent.resolve_selected_tool_names(None))
    return await _build_prompt_preview(agent.name, request, agent_id=config_key, role=_role(agent))


@router.post("/{id}/prompts/full-preview", response_model=SystemPromptPreviewResponse)
async def preview_system_prompt(
    request: SystemPromptPreviewRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> SystemPromptPreviewResponse:
    agent = await get_agent_by_id(id)
    await _require_blocks_prompt_authority(agent, _resolve_agent_db_id(agent, id))
    return await _preview_system_prompt_for_agent(
        request,
        id=id,
        agent=agent,
        current_user=current_user,
        credentials=credentials,
    )


async def _preview_system_prompt_for_agent(
    request: SystemPromptPreviewRequest,
    *,
    id: str,
    agent: Agent,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
) -> SystemPromptPreviewResponse:
    """
    Preview the outbound LLM messages for an agent request.
    """
    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        user_settings = await _load_user_settings(current_user.user_id)

        personalization_data = _extract_personalization(user_settings)
        if personalization_data is not None:
            set_personalization(personalization_data)
        set_memory_policy(request.memory_policy.model_dump() if request.memory_policy else None)

        # Bind agent_id so available_<r>s blocks resolve their junction grants
        # during the gather() below; without it the catalog comes back empty.
        if agent._db_agent_id:
            set_agent_id(agent._db_agent_id)
        set_agent_name(agent.name)
        # Bind the agent's enabled tool catalog so tool-gated blocks render
        # exactly as the live prompt does; the preview carries no per-request
        # tool selection, so this mirrors the live ``selected_tools=None`` path.
        set_tools(agent.resolve_selected_tool_names(None))
        agent_db_id = _resolve_agent_db_id(agent, id)

        allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
            agent_db_id=agent._db_agent_id,
            agent_name=agent.name,
            requested_kb_ids=request.knowledge_bases,
            current_user=current_user,
        )

        if request.skills is not None:
            set_skills(request.skills)
        if request.artifacts is not None:
            set_artifacts(request.artifacts)
        if allowed_kb_ids is not None:
            set_knowledge_bases(allowed_kb_ids)

        async def _resolve_context_refs() -> list[dict[str, Any]]:
            if not request.context_refs:
                return []
            try:
                return await resolve_entities(request.context_refs)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Context reference resolution failed for preview: {exc}")
                return []

        async def _search_kb() -> dict[str, Any] | None:
            if not allowed_kb_ids:
                return None
            try:
                search_params = SearchParams(
                    query=request.message or "",
                    top_k=DEFAULT_RETRIEVAL_TOP_K,
                    search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    enable_query_rewrite=False,
                )
                search_result = await search_knowledge_bases_by_ids(
                    kb_ids=allowed_kb_ids,
                    params=search_params,
                    limit=DEFAULT_RETRIEVAL_TOP_K,
                )
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Knowledge base search failed for preview: {exc}")
                return None
            if search_result.get("results") and search_result["total_results"] > 0:
                return search_result
            return None

        prompt_configs = await _load_prompt_configs(current_user.user_id)
        prompt_config = prompt_configs.get(agent_db_id) if isinstance(prompt_configs, dict) else None
        draft_db_prompt_blocks: list[dict[str, Any]] | None = None
        if request.prompt_config is not None:
            prompt_config_service = await get_prompt_config_service()
            try:
                prompt_config, draft_db_prompt_blocks = await prompt_config_service.preview_tenant_prompt_state(
                    agent_id=agent_db_id,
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
        # Auto-recall is opt-in: when the request carries no memory policy, or
        # the matching flag is off, the recall coroutine is never created — no
        # task, no awaitable, zero work. ``recall_*_for_memory_policy`` keeps its
        # own short-circuit as defense-in-depth.
        memory_policy = request.memory_policy
        archival_recall_task = (
            asyncio.create_task(
                recall_archival_for_memory_policy(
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
                recall_conversations_for_memory_policy(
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
        preview_results = await asyncio.gather(
            cast(Awaitable[Any], file_contents_task),
            cast(Awaitable[Any], context_refs_task),
            cast(Awaitable[Any], kb_results_task),
            cast(
                Awaitable[Any],
                build_registered_prompt_blocks(
                    agent.name,
                    owner_agent_id=agent_db_id,
                    role=_role(agent),
                    registry=prompt_block_registry,
                    prompt_config=prompt_config if isinstance(prompt_config, dict) else None,
                    db_prompt_blocks=draft_db_prompt_blocks,
                ),
            ),
            cast(Awaitable[Any], user_profile_task),
            *(cast(Awaitable[Any], task) for task in recall_tasks),
        )
        file_contents = cast(list[dict[str, Any]], preview_results[0])
        all_entities = cast(list[dict[str, Any]], preview_results[1])
        kb_results = cast(dict[str, Any] | None, preview_results[2])
        context_blocks_snapshot, db_prompt_blocks = cast(
            tuple[dict[str, str], list[dict[str, Any]]],
            preview_results[3],
        )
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
        except (ValueError, PromptBlockContractError) as exc:
            raise HTTPException(
                status_code=400,
                detail={"message": "Invalid prompt composition", "error": str(exc)},
            ) from exc
        user_profile = cast(dict[str, Any] | None, preview_results[4])
        archival_recall_results = (
            cast(list[str] | None, archival_recall_task.result()) if archival_recall_task is not None else None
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

        has_images = any(is_vision_file(content) for content in file_contents)
        if has_images and (not model or not supports_vision_model(model)):
            model = get_default_vision_model()

        llm_input = message_text
        if kb_results or file_contents or all_entities:
            packed = build_llm_input_with_context_tags(
                message=llm_input,
                kb_results=kb_results,
                file_contents=file_contents,
                entities=all_entities,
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

        memory_reminder_blocks: list[str] = []
        # The preview endpoint doesn't persist enrichment data — the dict
        # returned by the helper is dropped on purpose.
        _inject_memory_reminders(
            archival_recall_results,
            conversation_recall_body,
            memory_reminder_blocks,
            None,
        )

        user_message_content: Any | None = build_user_content(
            enriched_text=llm_input,
            file_contents=file_contents,
            model=model,
            image_detail=request.image_detail,
            has_images=has_images,
        )

        request_context = _build_request_context(
            current_user=current_user,
            user_settings=user_settings,
            client_timezone=request.client_timezone,
            user_profile=user_profile,
            prompt_configs=prompt_configs,
            session_context=request.session_context,
        )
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
        )
        if memory_reminder_blocks:
            runtime_prompt_groups.add_reminders(memory_reminder_blocks, name_prefix="memory_reminder")
        add_prompt_block_groups_to_request_context(request_context, runtime_prompt_groups, registered_prompt_groups)
        request_context.set_context_snapshots(build_context_snapshot_map(agent, id, context_blocks_snapshot))

        messages = agent._build_system_messages(request_context=request_context)
        if user_message_content:
            messages = messages + [{"role": "user", "content": user_message_content}]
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

        return SystemPromptPreviewResponse(
            system_prompt=system_prompt,
            messages=messages,
            tokens_estimated=estimated_tokens,
            rendered_blocks=rendered_blocks,
        )

    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - preview failures should be logged and shaped consistently.
        logger.error(f"Error previewing system prompt for agent {id}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to preview system prompt") from exc


@router.post("/{id}/prompts/validate")
async def validate_prompt_config(
    id: str,
    request: PromptConfigurationDraft,
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Validate prompt configuration."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _require_blocks_prompt_authority(agent, config_key)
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
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Get detailed information about a specific prompt block."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _require_blocks_prompt_authority(agent, config_key)
    catalog = await _prompt_catalog(agent.name, config_key, role=_role(agent))
    details = next((item for item in catalog if item.id == block_id), None)
    if details is None:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
    return details.model_dump(mode="json")


# =============================================================================
# SUB-AGENT ENDPOINTS
# =============================================================================


@router.get("/{id}/subagents/{subagent_id}/prompts/import-legacy/status")
async def get_subagent_legacy_prompt_import_status(
    id: str,
    subagent_id: str,
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
) -> dict[str, Any]:
    """Return legacy import status for a canonical sub-agent ID."""
    parent_agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(parent_agent, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    try:
        return await PromptAuthorityService.get_status(config_key)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{id}/subagents/{subagent_id}/prompts/import-legacy")
async def import_subagent_legacy_prompt_authority(
    id: str,
    subagent_id: str,
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
) -> dict[str, Any]:
    """Import one existing sub-agent's legacy prompt atomically."""
    parent_agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(parent_agent, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    return await _import_legacy_prompt(sub_agent, config_key, current_user)


@router.get(
    "/{id}/subagents/{subagent_id}/prompts/blocks",
    response_model=PromptBlocksResponse,
)
async def get_subagent_prompt_blocks(
    id: str,
    subagent_id: str,
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Get available prompt blocks for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    await _require_blocks_prompt_authority(sub_agent, config_key, subagent=True)
    blocks = await _prompt_catalog(sub_agent.name, config_key, role=_role(sub_agent))
    categories = sorted({block.category for block in blocks})
    defaults = _get_default_prompt_config(blocks)

    return PromptBlocksResponse(
        blocks=blocks,
        block_ids=defaults["block_ids"],
        available_categories=categories,
        catalog_revision=prompt_catalog_revision(blocks),
        available_inputs=list(USER_PROMPT_TEMPLATE_INPUTS),
    )


@router.get("/{id}/subagents/{subagent_id}/prompts/blocks/{block_id}")
async def get_subagent_prompt_block_details(
    id: str,
    subagent_id: str,
    block_id: str,
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Get detailed information about a specific prompt block for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    await _require_blocks_prompt_authority(sub_agent, config_key, subagent=True)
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
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Get current prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)
    config_agent_id = _resolve_agent_db_id(sub_agent, subagent_id)
    await _require_blocks_prompt_authority(sub_agent, config_agent_id, subagent=True)
    return await _load_config(config_agent_id, sub_agent.name, role=_role(sub_agent))


@router.put(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def save_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Save prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    await _require_blocks_prompt_authority(sub_agent, config_key, subagent=True)
    return await _save_and_persist(config_key, sub_agent.name, request, current_user, role=_role(sub_agent))


@router.delete(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def reset_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    expected_revision: int | None = Query(default=None, ge=1, strict=True),
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Reset sub-agent prompt configuration to defaults."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    await _require_blocks_prompt_authority(sub_agent, config_key, subagent=True)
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
    _current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
):
    """Generate prompt preview for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)
    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    await _require_blocks_prompt_authority(sub_agent, config_key, subagent=True)
    set_agent_name(sub_agent.name)
    if sub_agent_id := getattr(sub_agent, "_db_agent_id", None):
        set_agent_id(sub_agent_id)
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
    current_user: AuthenticatedPrincipal = Depends(_require_prompt_admin),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> SystemPromptPreviewResponse:
    parent_agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(parent_agent, subagent_id)
    await _require_blocks_prompt_authority(sub_agent, _resolve_agent_db_id(sub_agent, subagent_id), subagent=True)
    return await _preview_system_prompt_for_agent(
        request,
        id=subagent_id,
        agent=sub_agent,
        current_user=current_user,
        credentials=credentials,
    )
