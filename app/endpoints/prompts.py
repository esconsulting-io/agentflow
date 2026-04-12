"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

import asyncio
from typing import Any

import litellm
from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.endpoints.shared import (
    PromptBlocksResponse,
    PromptConfigurationRequest,
    PromptConfigurationResponse,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
    get_agent_by_id,
    get_sub_agent_by_id,
    logger,
)
from app.execution.attachments import format_message_with_attachments, gather_attachment_contents
from app.execution.request_preparation import (
    _build_request_context,
    _extract_personalization,
    _fetch_user_profile,
    _load_prompt_configs,
    _load_user_settings,
    _update_vision_message_text,
)
from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
)
from framework.context.entity_resolvers import resolve_entities
from framework.context.tool_context import set_personalization
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from framework.memory.memory_service import get_memory_block
from framework.memory.recall import search_archival_memory
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.models.enums import FileType
from framework.prompts.block_registry import global_prompt_block_registry
from framework.prompts.builder import (
    PromptBuilder,
    build_prompt_preview,
    get_agent_defaults,
    get_block_details,
    list_prompt_blocks,
    validate_prompt_configuration,
)
from framework.prompts.context_aggregation import build_llm_input_with_context_tags
from framework.services.prompt_config_service import get_prompt_config_service
from framework.vision import get_default_vision_model

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["prompt-configuration"],
)
security = HTTPBearer(auto_error=False)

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


def _get_prompt_config_agent_id(agent: Any, fallback_id: str) -> str:
    db_agent_id = getattr(agent, "_db_agent_id", None)
    if isinstance(db_agent_id, str) and db_agent_id.strip():
        return db_agent_id
    return fallback_id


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


@router.get("/{id}/prompts/blocks", response_model=PromptBlocksResponse)
async def get_prompt_blocks(id: str = Path(..., description="The agent ID")):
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


@router.get("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def get_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Get current prompt configuration for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _get_prompt_config_agent_id(agent, id)
    return await _load_config(config_key, agent.name, current_user)


@router.post("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_prompt_configuration(
    id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Save prompt configuration for an agent."""
    agent = await get_agent_by_id(id)
    config_key = _get_prompt_config_agent_id(agent, id)
    return await _save_and_persist(config_key, agent.name, request, current_user)


@router.put("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def update_prompt_configuration(
    id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Update prompt configuration for an agent."""
    return await save_prompt_configuration(id, request, current_user)


@router.delete("/{id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_prompt_configuration(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Reset agent prompt configuration to defaults."""
    agent = await get_agent_by_id(id)
    config_key = _get_prompt_config_agent_id(agent, id)
    await _reset_config(config_key, current_user)
    return await _load_config(config_key, agent.name, current_user)


@router.post("/{id}/prompts/preview")
async def get_prompt_preview(id: str, request: PromptConfigurationRequest):
    """Generate prompt preview."""
    agent = await get_agent_by_id(id)
    return build_prompt_preview(
        agent_name=agent.name,
        block_ids=request.block_ids,
        custom_instructions=request.custom_instructions,
    )


@router.post("/{id}/prompts/full-preview", response_model=SystemPromptPreviewResponse)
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
        _set_request_tool_context(current_user=current_user, credentials=credentials)
        user_settings, agent = await asyncio.gather(
            _load_user_settings(current_user.auth0_user_id),
            get_agent_by_id(id),
        )

        personalization_data = _extract_personalization(user_settings)
        if personalization_data is not None:
            set_personalization(personalization_data)

        async def _resolve_context_refs() -> list[dict[str, Any]]:
            if not request.context_refs:
                return []
            try:
                return await resolve_entities(request.context_refs)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Context reference resolution failed for preview: %s", exc)
                return []

        async def _search_kb() -> dict[str, Any] | None:
            if not request.knowledge_base_ids:
                return None
            try:
                search_result = await search_knowledge_bases_by_ids(
                    query=request.message or "",
                    kb_ids=request.knowledge_base_ids,
                    limit=DEFAULT_RETRIEVAL_TOP_K,
                    search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    enable_query_rewrite=False,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Knowledge base search failed for preview: %s", exc)
                return None
            if search_result.get("results") and search_result["total_results"] > 0:
                return search_result
            return None

        async def _fetch_attachments():
            try:
                return await gather_attachment_contents(request.attachment_ids)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        async def _recall_archival_memory():
            block = await get_memory_block(current_user.auth0_user_id, "archival")
            if not block or not block.content:
                return None
            return search_archival_memory(block.content, request.message or "") or None

        (
            file_contents,
            all_entities,
            kb_results,
            context_blocks_snapshot,
            archival_recall_results,
            user_profile,
            prompt_configs,
        ) = await asyncio.gather(
            _fetch_attachments(),
            _resolve_context_refs(),
            _search_kb(),
            global_prompt_block_registry.build_blocks(agent.name, tier="session"),
            _recall_archival_memory(),
            _fetch_user_profile(),
            _load_prompt_configs(current_user.auth0_user_id),
        )

        if request.attachment_ids and not file_contents:
            raise HTTPException(status_code=400, detail="No valid attachments found")

        message_text = request.message or ""
        model_override = request.model_override
        llm_input = message_text
        vision_message_parts = None

        has_images = bool(file_contents) and any(
            fc.get("metadata", {}).get("file_type") in IMAGE_FILE_TYPES for fc in file_contents
        )
        if has_images and not model_override:
            model_override = get_default_vision_model()

        if file_contents:
            llm_input, vision_message_parts = format_message_with_attachments(
                message=message_text,
                file_contents=file_contents,
                model_override=model_override,
                image_detail=request.image_detail,
                has_images=has_images,
            )

        if kb_results or file_contents or all_entities:
            packed = build_llm_input_with_context_tags(
                message=llm_input,
                kb_results=kb_results,
                file_contents=file_contents,
                entities=all_entities,
            )
            llm_input = packed.llm_input

        if archival_recall_results:
            recall_block = "<archival_memory>\n" + "\n".join(archival_recall_results) + "\n</archival_memory>"
            llm_input = recall_block + "\n\n" + llm_input

        user_message_content: Any | None = llm_input
        if vision_message_parts:
            user_message_content = _update_vision_message_text(vision_message_parts, llm_input)

        request_context = _build_request_context(
            current_user=current_user,
            user_settings=user_settings,
            client_timezone=request.client_timezone,
            user_profile=user_profile,
            prompt_configs=prompt_configs,
            session_context=request.session_context,
        )
        if context_blocks_snapshot:
            request_context["_context_snapshots"] = {agent.name: context_blocks_snapshot}

        messages = agent._build_system_messages(request_context=request_context)
        if user_message_content:
            messages = messages + [{"role": "user", "content": user_message_content}]
        messages = agent._inject_system_reminders_into_messages(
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
        logger.error("Error previewing system prompt for agent %s", id, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to preview system prompt") from None


@router.post("/{id}/prompts/validate")
async def validate_prompt_config(id: str, request: PromptConfigurationRequest):
    """Validate prompt configuration."""
    agent = await get_agent_by_id(id)
    return validate_prompt_configuration(agent.name, {"block_ids": request.block_ids})


@router.get("/{id}/prompts/blocks/{block_id}")
async def get_prompt_block_details(id: str, block_id: str):
    """Get detailed information about a specific prompt block."""
    agent = await get_agent_by_id(id)
    details = get_block_details(block_id, agent.name)
    if not details:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
    return details


@router.post("/{id}/prompts/analyze")
async def analyze_prompt_configuration(id: str, request: PromptConfigurationRequest):
    """Analyze a prompt configuration to determine dynamic vs static content."""
    agent = await get_agent_by_id(id)

    builder = PromptBuilder(agent.name)
    builder.custom_instructions = request.custom_instructions
    builder.set_enabled_blocks(request.block_ids)

    result = builder.build()

    return {
        "agent_id": id,
        "configuration_summary": {
            "total_blocks": len(request.block_ids),
            "has_custom_instructions": bool(request.custom_instructions),
        },
        "estimated_tokens": result.token_count,
        "build_timestamp": result.metadata.get("build_timestamp"),
    }


# =============================================================================
# SUB-AGENT ENDPOINTS
# =============================================================================


@router.get(
    "/{id}/subagents/{subagent_id}/prompts/blocks",
    response_model=PromptBlocksResponse,
)
async def get_subagent_prompt_blocks(id: str, subagent_id: str):
    """Get available prompt blocks for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    blocks_metadata = list_prompt_blocks(sub_agent.name)
    blocks_dict = [block.dict() for block in blocks_metadata]
    categories = list({block.category for block in blocks_metadata})

    return PromptBlocksResponse(
        blocks=blocks_dict,
        agent_defaults=_get_default_blocks(sub_agent.name),
        available_categories=sorted(categories),
    )


@router.get("/{id}/subagents/{subagent_id}/prompts/blocks/{block_id}")
async def get_subagent_prompt_block_details(id: str, subagent_id: str, block_id: str):
    """Get detailed information about a specific prompt block for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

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
)
async def get_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    current_user: Auth0User = Depends(get_current_user),
):
    """Get current prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    config_agent_id = _get_prompt_config_agent_id(sub_agent, subagent_id)
    return await _load_config(config_agent_id, sub_agent.name, current_user)


@router.post(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def save_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Save prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    config_key = _get_prompt_config_agent_id(sub_agent, subagent_id)
    return await _save_and_persist(config_key, sub_agent.name, request, current_user)


@router.put(
    "/{id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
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
)
async def reset_subagent_prompt_configuration(
    id: str,
    subagent_id: str,
    current_user: Auth0User = Depends(get_current_user),
):
    """Reset sub-agent prompt configuration to defaults."""
    agent = await get_agent_by_id(id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    config_key = _get_prompt_config_agent_id(sub_agent, subagent_id)
    await _reset_config(config_key, current_user)
    return await _load_config(config_key, sub_agent.name, current_user)


@router.post("/{id}/subagents/{subagent_id}/prompts/preview")
async def get_subagent_prompt_preview(id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Generate prompt preview for a sub-agent."""
    agent = await get_agent_by_id(id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    return build_prompt_preview(
        agent_name=sub_agent.name,
        block_ids=request.block_ids,
        custom_instructions=request.custom_instructions,
    )
