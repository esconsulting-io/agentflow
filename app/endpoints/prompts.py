"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import litellm

from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.endpoints.shared import (
    PromptBlocksResponse,
    PromptConfigurationRequest,
    PromptConfigurationResponse,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
    _resolve_agent_db_id,
    get_agent_by_id,
    logger,
    prompt_block_payloads_for_principal,
    recall_archival_for_memory_policy,
    recall_conversations_for_memory_policy,
    require_sub_agent,
)
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
    MAIN_AGENT_NAME,
)
from framework.context.entity_resolvers import resolve_entities
from framework.context.tool_context import set_agent_id, set_memory_policy, set_personalization
from framework.execution.attachments import build_user_content
from framework.execution.request_preparation import (
    _build_request_context,
    _extract_personalization,
    _fetch_user_profile,
    _load_prompt_configs,
    _load_user_settings,
)
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams
from framework.models.enums import FileType
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.builder import (
    build_prompt_preview,
    get_agent_defaults,
    get_block_details,
    list_prompt_blocks,
    validate_prompt_configuration,
)
from framework.prompts.context_aggregation import build_llm_input_with_context_tags
from framework.prompts.context_snapshots import build_context_snapshot_map
from framework.prompts.db_blocks import build_registered_prompt_blocks, dynamic_prompt_block_overrides
from framework.prompts.runtime_blocks import (
    add_system_blocks_to_request_context,
    add_user_blocks_to_request_context,
    route_prompt_blocks,
)
from framework.prompts.system_context import named_context_block
from framework.services.prompt_config_service import get_prompt_config_service
from framework.vision import get_default_vision_model
from tools.conversations._render import format_conversation_recall_best_effort

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["prompt-configuration"],
)
security = HTTPBearer(auto_error=False)
_PREVIEW_ARCHIVAL_RECALL_TIMEOUT = 5.0
_PREVIEW_CONVERSATION_RECALL_TIMEOUT = 5.0
# Bounds the format step (DB-bound conversation rehydrate); search-side
# timeout is _PREVIEW_CONVERSATION_RECALL_TIMEOUT above.
_PREVIEW_FORMAT_CONVERSATION_RECALL_TIMEOUT = 5.0

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


IMAGE_FILE_TYPES = FileType.image_types()


def _get_default_blocks(agent_name: str) -> list[str]:
    """Get default blocks for an agent from registry."""
    defaults_data = get_agent_defaults(agent_name)
    return defaults_data.get("all_blocks", [])


def _get_default_config(agent_name: str) -> PromptConfigurationResponse:
    """Return the code-defined default configuration for an agent."""
    return PromptConfigurationResponse(
        agent_name=agent_name,
        block_ids=_get_default_blocks(agent_name),
        custom_instructions=None,
        last_updated=None,
    )


def _validate_prompt_config(agent_name: str, request: PromptConfigurationRequest) -> None:
    """Validate prompt configuration request payload."""
    validation = validate_prompt_configuration(agent_name, {"block_ids": request.block_ids})

    if not validation["valid"]:
        raise HTTPException(status_code=400, detail=f"Invalid configuration: {validation['errors']}")


async def _load_config(config_key: str, agent_name: str, current_user: Auth0User) -> PromptConfigurationResponse:
    """Load prompt config from prompt config service; fall back to defaults."""
    prompt_config_service = await get_prompt_config_service()
    saved = await prompt_config_service.get_effective_prompt_config(
        agent_id=config_key,
        user_id=current_user.auth0_user_id,
    )
    if not isinstance(saved, dict):
        return _get_default_config(agent_name)

    block_ids = saved.get("block_ids")
    if not isinstance(block_ids, list):
        return _get_default_config(agent_name)

    return PromptConfigurationResponse(
        agent_name=agent_name,
        block_ids=block_ids,
        custom_instructions=saved.get("custom_instructions"),
        last_updated=saved.get("last_updated"),
    )


async def _persist_config(
    config_key: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User,
) -> dict[str, Any]:
    """Persist prompt config under the current user's prompt config rows."""
    prompt_config_service = await get_prompt_config_service()
    persisted = await prompt_config_service.upsert_user_prompt_config(
        agent_id=config_key,
        user_id=current_user.auth0_user_id,
        block_ids=request.block_ids,
        custom_instructions=request.custom_instructions,
    )
    return {
        "block_ids": list(persisted.block_ids),
        "custom_instructions": persisted.custom_instructions,
        "last_updated": persisted.updated_at.isoformat(),
    }


async def _reset_config(config_key: str, current_user: Auth0User) -> None:
    """Remove saved prompt config for current user/key."""
    prompt_config_service = await get_prompt_config_service()
    await prompt_config_service.delete_user_prompt_config(
        agent_id=config_key,
        user_id=current_user.auth0_user_id,
    )


async def _save_and_persist(
    config_key: str,
    agent_name: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User,
) -> PromptConfigurationResponse:
    _validate_prompt_config(agent_name, request)
    persisted = await _persist_config(config_key, request, current_user)
    return PromptConfigurationResponse(
        agent_name=agent_name,
        block_ids=persisted["block_ids"],
        custom_instructions=persisted.get("custom_instructions"),
        last_updated=persisted.get("last_updated"),
    )


# =============================================================================
# AGENT ENDPOINTS
# =============================================================================


@router.get("/{id}/prompts/blocks", response_model=PromptBlocksResponse, include_in_schema=False)
async def get_prompt_blocks(
    id: str = Path(..., description="The agent ID"),
    _current_user: Auth0User = Depends(get_current_user),
):
    """Get available prompt blocks for an agent."""
    agent = await get_agent_by_id(id)
    blocks_metadata = list_prompt_blocks(agent.name)
    blocks_dict = [block.dict() for block in blocks_metadata]
    categories = list({block.category for block in blocks_metadata})

    return PromptBlocksResponse(
        blocks=blocks_dict,
        agent_defaults=_get_default_blocks(agent.name),
        available_categories=sorted(categories),
    )


@router.get("/{id}/prompts/config", response_model=PromptConfigurationResponse, include_in_schema=False)
async def get_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Get current prompt configuration for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    return await _load_config(config_key, agent.name, current_user)


@router.post("/{id}/prompts/config", response_model=PromptConfigurationResponse, include_in_schema=False)
async def save_prompt_configuration(
    id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Save prompt configuration for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    return await _save_and_persist(config_key, agent.name, request, current_user)


@router.put("/{id}/prompts/config", response_model=PromptConfigurationResponse, include_in_schema=False)
async def update_prompt_configuration(
    id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Update prompt configuration for an agent."""
    return await save_prompt_configuration(id, request, current_user)


@router.delete("/{id}/prompts/config", response_model=PromptConfigurationResponse, include_in_schema=False)
async def reset_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Reset agent prompt configuration to defaults."""
    agent = await get_agent_by_id(id)
    config_key = _resolve_agent_db_id(agent, id)
    await _reset_config(config_key, current_user)
    return await _load_config(config_key, agent.name, current_user)


@router.post("/{id}/prompts/preview", include_in_schema=False)
async def get_prompt_preview(
    id: str,
    request: PromptConfigurationRequest,
    _current_user: Auth0User = Depends(get_current_user),
):
    """Generate prompt preview."""
    agent = await get_agent_by_id(id)
    return build_prompt_preview(
        agent_name=agent.name,
        block_ids=request.block_ids,
        custom_instructions=request.custom_instructions,
    )


@router.post("/{id}/prompts/full-preview", response_model=SystemPromptPreviewResponse, include_in_schema=False)
async def preview_system_prompt(
    request: SystemPromptPreviewRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """
    Preview the outbound LLM messages for an agent request.
    """
    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        user_settings, agent = await asyncio.gather(
            _load_user_settings(current_user.auth0_user_id),
            get_agent_by_id(id),
        )

        personalization_data = _extract_personalization(user_settings) if agent.name == MAIN_AGENT_NAME else None
        if personalization_data is not None:
            set_personalization(personalization_data)
        set_memory_policy(request.memory_policy.model_dump() if request.memory_policy else None)

        # Bind agent_id so available_<r>s blocks resolve their junction grants
        # during the gather() below; without it the catalog comes back empty.
        if agent._db_agent_id:
            set_agent_id(agent._db_agent_id)
        agent_db_id = _resolve_agent_db_id(agent, id)

        async def _resolve_context_refs() -> list[dict[str, Any]]:
            if not request.context_refs:
                return []
            try:
                return await resolve_entities(request.context_refs)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Context reference resolution failed for preview: {exc}")
                return []

        async def _search_kb() -> dict[str, Any] | None:
            if not request.knowledge_bases:
                return None
            try:
                search_params = SearchParams(
                    query=request.message or "",
                    top_k=DEFAULT_RETRIEVAL_TOP_K,
                    search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    enable_query_rewrite=False,
                )
                knowledge_bases = await asyncio.gather(
                    *(get_authorized_kb_from_database(kb_id, current_user) for kb_id in request.knowledge_bases)
                )
                search_result = await search_multiple_kbs(
                    knowledge_bases=knowledge_bases,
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

        (
            file_contents,
            all_entities,
            kb_results,
            prompt_block_sources,
            archival_recall_results,
            user_profile,
            prompt_configs,
        ) = await asyncio.gather(
            gather_authorized_attachment_contents(request.attachment_ids, current_user),
            _resolve_context_refs(),
            _search_kb(),
            build_registered_prompt_blocks(agent.name, registry=prompt_block_registry),
            recall_archival_for_memory_policy(
                memory_policy=request.memory_policy,
                user_id=current_user.auth0_user_id,
                message=request.message,
                agent_id=agent_db_id,
                timeout_sec=_PREVIEW_ARCHIVAL_RECALL_TIMEOUT,
                label="prompt_preview archival_recall",
            ),
            _fetch_user_profile(),
            _load_prompt_configs(current_user.auth0_user_id),
        )
        context_blocks_snapshot, db_prompt_blocks = prompt_block_sources  # type: ignore[misc]

        if request.attachment_ids and not file_contents:
            raise HTTPException(status_code=400, detail="No valid attachments found")

        message_text = request.message or ""
        model = request.model

        has_images = bool(file_contents) and any(
            fc.get("metadata", {}).get("file_type") in IMAGE_FILE_TYPES for fc in file_contents
        )
        if has_images and not model:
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

        # Mirror chat's sequential conversation auto-recall so preview shows
        # the same ``<past_conversations>`` block the live turn would inject.
        conversation_recall_matches = await recall_conversations_for_memory_policy(
            memory_policy=request.memory_policy,
            user_id=current_user.auth0_user_id,
            agent_id=agent_db_id,
            query=message_text,
            timeout_sec=_PREVIEW_CONVERSATION_RECALL_TIMEOUT,
            label="prompt_preview conversation_recall",
        )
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
        if archival_recall_results:
            memory_reminder_blocks.append(named_context_block("archival_memory", "\n".join(archival_recall_results)))
        if conversation_recall_body:
            memory_reminder_blocks.append(named_context_block("past_conversations", conversation_recall_body))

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
            request_context["memory_policy"] = request.memory_policy.model_dump()
        prompt_block_overrides = dynamic_prompt_block_overrides(db_prompt_blocks)
        if prompt_block_overrides:
            request_context["_prompt_block_overrides"] = prompt_block_overrides
        prompt_block_payloads = list(db_prompt_blocks or [])
        if request.prompt_blocks:
            prompt_block_payloads.extend(
                await prompt_block_payloads_for_principal(request.prompt_blocks, current_principal=current_user)
            )
        runtime_prompt_groups = route_prompt_blocks(prompt_block_payloads)
        add_system_blocks_to_request_context(request_context, runtime_prompt_groups.sorted_system())
        add_user_blocks_to_request_context(
            request_context,
            prefixes=runtime_prompt_groups.sorted_user_prefixes(),
            reminders=[*runtime_prompt_groups.sorted_user_reminders(), *memory_reminder_blocks],
        )
        if context_blocks_snapshot:
            request_context["_context_snapshots"] = build_context_snapshot_map(agent, id, context_blocks_snapshot)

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
        estimated_tokens = litellm.token_counter(model=DEFAULT_AGENT_LLM_MODEL, messages=messages)

        return SystemPromptPreviewResponse(
            system_prompt=system_prompt,
            messages=messages,
            tokens_estimated=estimated_tokens,
        )

    except HTTPException:
        raise
    except (RuntimeError, OSError):
        logger.error(f"Error previewing system prompt for agent {id}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to preview system prompt") from None


@router.post("/{id}/prompts/validate", include_in_schema=False)
async def validate_prompt_config(
    id: str,
    request: PromptConfigurationRequest,
    _current_user: Auth0User = Depends(get_current_user),
):
    """Validate prompt configuration."""
    agent = await get_agent_by_id(id)
    return validate_prompt_configuration(agent.name, {"block_ids": request.block_ids})


@router.get("/{id}/prompts/blocks/{block_id}", include_in_schema=False)
async def get_prompt_block_details(
    id: str,
    block_id: str,
    _current_user: Auth0User = Depends(get_current_user),
):
    """Get detailed information about a specific prompt block."""
    agent = await get_agent_by_id(id)
    details = get_block_details(block_id, agent.name)
    if not details:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
    return details


# =============================================================================
# SUB-AGENT ENDPOINTS
# =============================================================================


@router.get(
    "/{id}/subagents/{subagent_id}/prompts/blocks",
    response_model=PromptBlocksResponse,
    include_in_schema=False,
)
async def get_subagent_prompt_blocks(
    id: str,
    subagent_id: str,
    _current_user: Auth0User = Depends(get_current_user),
):
    """Get available prompt blocks for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    blocks_metadata = list_prompt_blocks(sub_agent.name)
    blocks_dict = [block.dict() for block in blocks_metadata]
    categories = list({block.category for block in blocks_metadata})

    return PromptBlocksResponse(
        blocks=blocks_dict,
        agent_defaults=_get_default_blocks(sub_agent.name),
        available_categories=sorted(categories),
    )


@router.get("/{id}/subagents/{subagent_id}/prompts/blocks/{block_id}", include_in_schema=False)
async def get_subagent_prompt_block_details(
    id: str,
    subagent_id: str,
    block_id: str,
    _current_user: Auth0User = Depends(get_current_user),
):
    """Get detailed information about a specific prompt block for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    details = get_block_details(block_id, sub_agent.name)
    if not details:
        raise HTTPException(
            status_code=404,
            detail=f"Block '{block_id}' not found for sub-agent '{sub_agent.name}'",
        )
    return details


@router.get(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
    include_in_schema=False,
)
async def get_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    current_user: Auth0User = Depends(get_current_user),
):
    """Get current prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    config_agent_id = _resolve_agent_db_id(sub_agent, subagent_id)
    return await _load_config(config_agent_id, sub_agent.name, current_user)


@router.post(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
    include_in_schema=False,
)
async def save_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Save prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    return await _save_and_persist(config_key, sub_agent.name, request, current_user)


@router.put(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
    include_in_schema=False,
)
async def update_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Update prompt configuration for a sub-agent."""
    return await save_subagent_prompt_configuration(id, subagent_id, request, current_user)


@router.delete(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
    include_in_schema=False,
)
async def reset_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    current_user: Auth0User = Depends(get_current_user),
):
    """Reset sub-agent prompt configuration to defaults."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    config_key = _resolve_agent_db_id(sub_agent, subagent_id)
    await _reset_config(config_key, current_user)
    return await _load_config(config_key, sub_agent.name, current_user)


@router.post("/{id}/subagents/{subagent_id}/prompts/preview", include_in_schema=False)
async def get_subagent_prompt_preview(
    id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    _current_user: Auth0User = Depends(get_current_user),
):
    """Generate prompt preview for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await require_sub_agent(agent, subagent_id)

    return build_prompt_preview(
        agent_name=sub_agent.name,
        block_ids=request.block_ids,
        custom_instructions=request.custom_instructions,
    )
