"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

import asyncio
from typing import Any, Awaitable, cast

from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.security import HTTPAuthorizationCredentials
import litellm

from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.endpoints.shared import (
    PromptBlocksResponse,
    PromptConfigurationRequest,
    PromptConfigurationResponse,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
    _inject_memory_reminders,
    _resolve_agent_db_id,
    get_agent_by_id,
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
from framework.agents.identity import is_main_agent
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
from framework.prompts.agent_blocks import get_agent_blocks_with_overrides
from framework.prompts.agent_targets import validate_agent_execution_role
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.builder import (
    build_prompt_preview as build_static_prompt_preview,
    get_block_details,
    list_prompt_blocks,
    validate_prompt_configuration,
)
from framework.prompts.configuration import CUSTOM_INSTRUCTIONS_BLOCK_ID, validate_prompt_block_ids
from framework.prompts.context_aggregation import build_llm_input_with_context_tags
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import (
    build_registered_prompt_blocks,
    load_db_prompt_blocks,
    registered_prompt_block_overrides,
    runtime_db_prompt_blocks,
)
from framework.prompts.metadata_overrides import validate_prompt_block_overrides
from framework.prompts.runtime_blocks import (
    add_prompt_block_groups_to_request_context,
    get_configurable_dynamic_block_ids,
    get_default_dynamic_block_ids,
    route_prompt_blocks,
    route_registered_prompt_blocks,
)
from framework.services.prompt_config_service import get_prompt_config_service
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

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


async def _load_prompt_block_overrides(agent_name: str) -> dict[str, dict[str, Any]]:
    return registered_prompt_block_overrides(await load_db_prompt_blocks(agent_name, include_disabled=True))


def _role(agent: Agent) -> str | None:
    return validate_agent_execution_role(agent.role)


def _get_default_prompt_config(
    agent_name: str,
    *,
    role: Any = None,
    prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Get default static and dynamic block selections for an agent."""
    static_block_ids = get_agent_blocks_with_overrides(
        agent_name,
        role=role,
        prompt_block_overrides=prompt_block_overrides,
    )
    dynamic_block_ids = get_default_dynamic_block_ids(
        agent_name,
        role=role,
        prompt_block_overrides=prompt_block_overrides,
    )
    return {
        "static_block_ids": validate_prompt_block_ids(static_block_ids, field_name="static_block_ids"),
        "dynamic_block_ids": validate_prompt_block_ids(dynamic_block_ids, field_name="dynamic_block_ids"),
    }


def _validate_prompt_config(
    agent_name: str,
    request: PromptConfigurationRequest,
    *,
    role: Any = None,
    prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Validate prompt configuration request payload."""
    validation = validate_prompt_configuration(
        agent_name,
        {
            "static_block_ids": request.static_block_ids,
            "dynamic_block_ids": request.dynamic_block_ids,
            "role": role,
            "prompt_block_overrides": validate_prompt_block_overrides(prompt_block_overrides),
        },
    )

    if not validation["valid"]:
        raise HTTPException(status_code=400, detail=f"Invalid configuration: {validation['errors']}")


def _reconcile_saved_prompt_config(
    agent_name: str,
    saved: dict[str, Any],
    *,
    role: Any = None,
    prompt_block_overrides: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Return saved prompt config filtered to blocks available in the current catalog."""
    static_block_ids = validate_prompt_block_ids(saved.get("static_block_ids"), field_name="static_block_ids")
    dynamic_block_ids = validate_prompt_block_ids(saved.get("dynamic_block_ids"), field_name="dynamic_block_ids")

    allowed_static_block_ids = {
        block.id
        for block in list_prompt_blocks(
            agent_name,
            role=role,
            prompt_block_overrides=prompt_block_overrides,
        )
        if block.block_type == "static"
    }
    allowed_static_block_ids.add(CUSTOM_INSTRUCTIONS_BLOCK_ID)
    allowed_dynamic_block_ids = set(
        get_configurable_dynamic_block_ids(
            agent_name,
            role=role,
            prompt_block_overrides=prompt_block_overrides,
        )
    )

    reconciled_static_block_ids = [block_id for block_id in static_block_ids if block_id in allowed_static_block_ids]
    reconciled_dynamic_block_ids = [block_id for block_id in dynamic_block_ids if block_id in allowed_dynamic_block_ids]
    removed_static_block_ids = [block_id for block_id in static_block_ids if block_id not in allowed_static_block_ids]
    removed_dynamic_block_ids = [
        block_id for block_id in dynamic_block_ids if block_id not in allowed_dynamic_block_ids
    ]
    if removed_static_block_ids or removed_dynamic_block_ids:
        logger.warning(
            "Saved prompt configuration references unavailable prompt blocks; omitting them from response",
            event="prompt_config.saved_blocks_unavailable",
            data={
                "agent_name": agent_name,
                "static_block_ids": removed_static_block_ids,
                "dynamic_block_ids": removed_dynamic_block_ids,
            },
        )
    return {
        "static_block_ids": reconciled_static_block_ids,
        "dynamic_block_ids": reconciled_dynamic_block_ids,
        "custom_instructions": saved.get("custom_instructions"),
        "last_updated": saved.get("last_updated"),
    }


async def _load_config(
    config_key: str,
    agent_name: str,
    current_user: AuthenticatedPrincipal,
    *,
    role: Any = None,
) -> PromptConfigurationResponse:
    """Load prompt config from prompt config service; fall back to defaults."""
    prompt_config_service = await get_prompt_config_service()
    saved = await prompt_config_service.get_effective_prompt_config(
        agent_id=config_key,
        user_id=current_user.user_id,
    )
    prompt_block_overrides = await _load_prompt_block_overrides(agent_name)
    if not isinstance(saved, dict):
        defaults = _get_default_prompt_config(
            agent_name,
            role=role,
            prompt_block_overrides=prompt_block_overrides,
        )
        return PromptConfigurationResponse(
            agent_name=agent_name,
            static_block_ids=defaults["static_block_ids"],
            dynamic_block_ids=defaults["dynamic_block_ids"],
            custom_instructions=None,
            last_updated=None,
        )

    reconciled = _reconcile_saved_prompt_config(
        agent_name,
        saved,
        role=role,
        prompt_block_overrides=prompt_block_overrides,
    )
    return PromptConfigurationResponse(
        agent_name=agent_name,
        static_block_ids=reconciled["static_block_ids"],
        dynamic_block_ids=reconciled["dynamic_block_ids"],
        custom_instructions=reconciled["custom_instructions"],
        last_updated=reconciled["last_updated"],
    )


async def _persist_config(
    config_key: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal,
) -> dict[str, Any]:
    """Persist prompt config under the current user's prompt config rows."""
    prompt_config_service = await get_prompt_config_service()
    persisted = await prompt_config_service.upsert_user_prompt_config(
        agent_id=config_key,
        user_id=current_user.user_id,
        static_block_ids=request.static_block_ids,
        dynamic_block_ids=request.dynamic_block_ids,
        custom_instructions=request.custom_instructions,
    )
    return {
        "static_block_ids": list(persisted.static_block_ids),
        "dynamic_block_ids": list(persisted.dynamic_block_ids),
        "custom_instructions": persisted.custom_instructions,
        "last_updated": persisted.updated_at.isoformat(),
    }


async def _build_prompt_preview(
    agent_name: str,
    request: PromptConfigurationRequest,
    *,
    role: Any = None,
) -> dict[str, Any]:
    """Build the lightweight prompt-builder preview for root agents and sub-agents."""
    db_prompt_blocks = await load_db_prompt_blocks(agent_name, include_disabled=True)
    prompt_block_overrides = registered_prompt_block_overrides(db_prompt_blocks)
    _validate_prompt_config(
        agent_name,
        request,
        role=role,
        prompt_block_overrides=prompt_block_overrides,
    )
    preview = build_static_prompt_preview(
        agent_name=agent_name,
        role=role,
        static_block_ids=request.static_block_ids,
        custom_instructions=request.custom_instructions,
        prompt_block_overrides=prompt_block_overrides,
    )
    prompt_config = {"dynamic_block_ids": request.dynamic_block_ids}
    context_blocks_snapshot, _ = await build_registered_prompt_blocks(
        agent_name,
        role=role,
        prompt_config=prompt_config,
        db_prompt_blocks=db_prompt_blocks,
    )
    dynamic_groups = route_registered_prompt_blocks(
        context_blocks_snapshot,
        agent_name=agent_name,
        prompt_block_overrides=prompt_block_overrides,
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


async def _reset_config(config_key: str, current_user: AuthenticatedPrincipal) -> None:
    """Remove saved prompt config for current user/key."""
    prompt_config_service = await get_prompt_config_service()
    await prompt_config_service.delete_user_prompt_config(
        agent_id=config_key,
        user_id=current_user.user_id,
    )


async def _save_and_persist(
    config_key: str,
    agent_name: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal,
    *,
    role: Any = None,
) -> PromptConfigurationResponse:
    prompt_block_overrides = await _load_prompt_block_overrides(agent_name)
    _validate_prompt_config(agent_name, request, role=role, prompt_block_overrides=prompt_block_overrides)
    persisted = await _persist_config(config_key, request, current_user)
    return PromptConfigurationResponse(
        agent_name=agent_name,
        static_block_ids=persisted["static_block_ids"],
        dynamic_block_ids=persisted["dynamic_block_ids"],
        custom_instructions=persisted.get("custom_instructions"),
        last_updated=persisted.get("last_updated"),
    )


# =============================================================================
# AGENT ENDPOINTS
# =============================================================================


@router.get("/{id}/prompts/blocks", response_model=PromptBlocksResponse)
async def get_prompt_blocks(
    id: str = Path(..., description="The agent ID"),
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Get available prompt blocks for an agent."""
    agent = await get_agent_by_id(id)
    prompt_block_overrides = await _load_prompt_block_overrides(agent.name)
    blocks_dict = [
        block.dict()
        for block in list_prompt_blocks(
            agent.name,
            role=_role(agent),
            prompt_block_overrides=prompt_block_overrides,
        )
    ]
    categories = sorted({category for block in blocks_dict if isinstance(category := block.get("category"), str)})
    defaults = _get_default_prompt_config(
        agent.name,
        role=_role(agent),
        prompt_block_overrides=prompt_block_overrides,
    )

    return PromptBlocksResponse(
        blocks=blocks_dict,
        static_block_ids=defaults["static_block_ids"],
        dynamic_block_ids=defaults["dynamic_block_ids"],
        available_categories=categories,
    )


@router.get("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def get_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Get current prompt configuration for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    return await _load_config(config_key, agent.name, current_user, role=_role(agent))


@router.put("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_prompt_configuration(
    id: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Save prompt configuration for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    return await _save_and_persist(config_key, agent.name, request, current_user, role=_role(agent))


@router.delete("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Reset agent prompt configuration to defaults."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _reset_config(config_key, current_user)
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
    return await _load_config(config_key, agent.name, current_user, role=_role(agent))


@router.post("/{id}/prompts/preview")
async def get_prompt_preview(
    id: str,
    request: PromptConfigurationRequest,
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Generate prompt preview."""
    agent = await get_agent_by_id(id)
    set_agent_name(agent.name)
    if agent._db_agent_id:
        set_agent_id(agent._db_agent_id)
    set_tools(agent.resolve_selected_tool_names(None))
    return await _build_prompt_preview(agent.name, request, role=_role(agent))


@router.post("/{id}/prompts/full-preview", response_model=SystemPromptPreviewResponse)
async def preview_system_prompt(
    request: SystemPromptPreviewRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """
    Preview the outbound LLM messages for an agent request.
    """
    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        user_settings, agent = await asyncio.gather(
            _load_user_settings(current_user.user_id),
            get_agent_by_id(id),
        )

        personalization_data = _extract_personalization(user_settings) if is_main_agent(agent) else None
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
                    role=_role(agent),
                    registry=prompt_block_registry,
                    prompt_config=prompt_config if isinstance(prompt_config, dict) else None,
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
            agent_name=agent.name,
            user_settings=user_settings,
            client_timezone=request.client_timezone,
            user_profile=user_profile,
            prompt_configs=prompt_configs,
            session_context=request.session_context,
        )
        if request.memory_policy:
            request_context.set_memory_policy(request.memory_policy.model_dump())
        prompt_block_overrides = registered_prompt_block_overrides(db_prompt_blocks)
        if prompt_block_overrides:
            request_context.set_prompt_block_overrides(prompt_block_overrides)
        prompt_block_payloads = runtime_db_prompt_blocks(db_prompt_blocks)
        if request.prompt_blocks:
            prompt_block_payloads.extend(
                await prompt_block_payloads_for_principal(request.prompt_blocks, current_principal=current_user)
            )
        runtime_prompt_groups = route_prompt_blocks(prompt_block_payloads)
        registered_prompt_groups = route_registered_prompt_blocks(
            context_blocks_snapshot,
            agent_name=agent.name,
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

        return SystemPromptPreviewResponse(
            system_prompt=system_prompt,
            messages=messages,
            tokens_estimated=estimated_tokens,
        )

    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - preview failures should be logged and shaped consistently.
        logger.error(f"Error previewing system prompt for agent {id}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to preview system prompt") from exc


@router.post("/{id}/prompts/validate")
async def validate_prompt_config(
    id: str,
    request: PromptConfigurationRequest,
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Validate prompt configuration."""
    agent = await get_agent_by_id(id)
    prompt_block_overrides = await _load_prompt_block_overrides(agent.name)
    return validate_prompt_configuration(
        agent.name,
        {
            "static_block_ids": request.static_block_ids,
            "dynamic_block_ids": request.dynamic_block_ids,
            "role": _role(agent),
            "prompt_block_overrides": prompt_block_overrides,
        },
    )


@router.get("/{id}/prompts/blocks/{block_id}")
async def get_prompt_block_details(
    id: str,
    block_id: str,
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Get detailed information about a specific prompt block."""
    agent = await get_agent_by_id(id)
    prompt_block_overrides = await _load_prompt_block_overrides(agent.name)
    details = get_block_details(
        block_id,
        agent.name,
        role=_role(agent),
        prompt_block_overrides=prompt_block_overrides,
    )
    if not details:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
    return details


# =============================================================================
# SUB-AGENT ENDPOINTS
# =============================================================================


@router.get(
    "/{id}/subagents/{subagent_id}/prompts/blocks",
    response_model=PromptBlocksResponse,
)
async def get_subagent_prompt_blocks(
    id: str,
    subagent_id: str,
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Get available prompt blocks for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    prompt_block_overrides = await _load_prompt_block_overrides(sub_agent.name)
    blocks_dict = [
        block.dict()
        for block in list_prompt_blocks(
            sub_agent.name,
            role=_role(sub_agent),
            prompt_block_overrides=prompt_block_overrides,
        )
    ]
    categories = sorted({category for block in blocks_dict if isinstance(category := block.get("category"), str)})
    defaults = _get_default_prompt_config(
        sub_agent.name,
        role=_role(sub_agent),
        prompt_block_overrides=prompt_block_overrides,
    )

    return PromptBlocksResponse(
        blocks=blocks_dict,
        static_block_ids=defaults["static_block_ids"],
        dynamic_block_ids=defaults["dynamic_block_ids"],
        available_categories=categories,
    )


@router.get("/{id}/subagents/{subagent_id}/prompts/blocks/{block_id}")
async def get_subagent_prompt_block_details(
    id: str,
    subagent_id: str,
    block_id: str,
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Get detailed information about a specific prompt block for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    prompt_block_overrides = await _load_prompt_block_overrides(sub_agent.name)
    details = get_block_details(
        block_id,
        sub_agent.name,
        role=_role(sub_agent),
        prompt_block_overrides=prompt_block_overrides,
    )
    if not details:
        raise HTTPException(
            status_code=404,
            detail=f"Block '{block_id}' not found for sub-agent '{sub_agent.name}'",
        )
    return details


@router.get(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def get_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Get current prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    config_agent_id = _resolve_agent_db_id(sub_agent, subagent_id)
    return await _load_config(config_agent_id, sub_agent.name, current_user, role=_role(sub_agent))


@router.put(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def save_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Save prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    return await _save_and_persist(config_key, sub_agent.name, request, current_user, role=_role(sub_agent))


@router.delete(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def reset_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Reset sub-agent prompt configuration to defaults."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    await _reset_config(config_key, current_user)
    return await _load_config(config_key, sub_agent.name, current_user, role=_role(sub_agent))


@router.post("/{id}/subagents/{subagent_id}/prompts/preview")
async def get_subagent_prompt_preview(
    id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Generate prompt preview for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)
    set_agent_name(sub_agent.name)
    if sub_agent_id := getattr(sub_agent, "_db_agent_id", None):
        set_agent_id(sub_agent_id)
    set_tools(sub_agent.resolve_selected_tool_names(None))
    return await _build_prompt_preview(sub_agent.name, request, role=_role(sub_agent))
