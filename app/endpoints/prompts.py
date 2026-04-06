"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

import asyncio
from datetime import datetime, timezone
from typing import Any

import litellm
from fastapi import APIRouter, Depends, HTTPException, Path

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
from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
)
from framework.attachments import get_attachment_content
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.prompts.builder import (
    PromptBuilder,
    build_prompt_preview,
    get_agent_defaults,
    get_block_details,
    list_prompt_blocks,
    validate_prompt_configuration,
)
from framework.prompts.context_aggregation import build_llm_input_with_context_tags
from framework.services.settings_service import get_settings_service
from framework.vision import create_vision_message

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["prompt-configuration"],
)

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def _extract_text_parts_from_vision_content(enhanced_content: list[dict[str, Any]]) -> str:
    """Extract text parts from vision message content."""
    text_parts = [p["text"] for p in enhanced_content if isinstance(p, dict) and p.get("type") == "text"]
    return "\n".join(text_parts)


def _get_default_blocks(agent_name: str) -> list[str]:
    """Get default blocks for an agent from registry."""
    defaults_data = get_agent_defaults(agent_name)
    return defaults_data.get("all_blocks", [])


def _get_default_config(agent_name: str) -> PromptConfigurationResponse:
    """Return the code-defined default configuration for an agent."""
    return PromptConfigurationResponse(
        agent_name=agent_name,
        selected_blocks=_get_default_blocks(agent_name),
        include_datetime=True,
        custom_instructions=None,
        block_overrides=None,
        custom_blocks=None,
        block_order=None,
        last_updated=None,
    )


async def _save_config(agent_name: str, request: PromptConfigurationRequest) -> dict[str, Any]:
    """Validate and persist prompt configuration for current user."""
    validation = validate_prompt_configuration(agent_name, {"selected_blocks": request.selected_blocks})

    if not validation["valid"]:
        raise HTTPException(status_code=400, detail=f"Invalid configuration: {validation['errors']}")

    persisted = {
        "selected_blocks": request.selected_blocks,
        "include_datetime": request.include_datetime,
        "custom_instructions": request.custom_instructions,
        "block_overrides": request.block_overrides,
        "custom_blocks": request.custom_blocks,
        "block_order": request.block_order,
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }
    return persisted


async def _load_config(config_key: str, agent_name: str, current_user: Auth0User) -> PromptConfigurationResponse:
    """Load prompt config from user settings; fall back to defaults."""
    settings_service = await get_settings_service()
    settings = await settings_service.get_settings(current_user.auth0_user_id)
    saved = ((settings.get("prompt_configurations") or {}).get(config_key)) if isinstance(settings, dict) else None
    if not isinstance(saved, dict):
        return _get_default_config(agent_name)

    selected_blocks = saved.get("selected_blocks")
    if not isinstance(selected_blocks, list):
        return _get_default_config(agent_name)

    return PromptConfigurationResponse(
        agent_name=agent_name,
        selected_blocks=selected_blocks,
        include_datetime=bool(saved.get("include_datetime", True)),
        custom_instructions=saved.get("custom_instructions"),
        block_overrides=saved.get("block_overrides"),
        custom_blocks=saved.get("custom_blocks"),
        block_order=saved.get("block_order"),
        last_updated=saved.get("last_updated"),
    )


async def _persist_config(config_key: str, persisted: dict[str, Any], current_user: Auth0User) -> None:
    """Persist prompt config under current user's settings namespace."""
    settings_service = await get_settings_service()
    await settings_service.update_user_settings(
        current_user.auth0_user_id,
        {"prompt_configurations": {config_key: persisted}},
    )


async def _reset_config(config_key: str, current_user: Auth0User) -> None:
    """Remove saved prompt config for current user/key."""
    settings_service = await get_settings_service()
    settings = await settings_service.get_settings(current_user.auth0_user_id)
    prompt_configs = dict(settings.get("prompt_configurations") or {})
    if config_key in prompt_configs:
        prompt_configs.pop(config_key, None)
        await settings_service.update_user_settings(
            current_user.auth0_user_id,
            {"prompt_configurations": prompt_configs},
        )


async def _save_and_persist(
    config_key: str,
    agent_name: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User,
) -> PromptConfigurationResponse:
    persisted = await _save_config(agent_name, request)
    await _persist_config(config_key, persisted, current_user)
    return PromptConfigurationResponse(
        agent_name=agent_name,
        selected_blocks=persisted["selected_blocks"],
        include_datetime=bool(persisted["include_datetime"]),
        custom_instructions=persisted.get("custom_instructions"),
        block_overrides=persisted.get("block_overrides"),
        custom_blocks=persisted.get("custom_blocks"),
        block_order=persisted.get("block_order"),
        last_updated=persisted.get("last_updated"),
    )


# =============================================================================
# AGENT ENDPOINTS
# =============================================================================


@router.get("/{agent_id}/prompts/blocks", response_model=PromptBlocksResponse)
async def get_prompt_blocks(agent_id: str = Path(..., description="The agent ID")):
    """Get available prompt blocks for an agent."""
    agent = await get_agent_by_id(agent_id)
    blocks_metadata = list_prompt_blocks(agent.name)
    blocks_dict = [block.dict() for block in blocks_metadata]
    categories = list({block.category for block in blocks_metadata})

    return PromptBlocksResponse(
        blocks=blocks_dict,
        agent_defaults=_get_default_blocks(agent.name),
        available_categories=sorted(categories),
    )


@router.get("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def get_prompt_configuration(
    agent_id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Get current prompt configuration for an agent."""
    agent = await get_agent_by_id(agent_id)
    return await _load_config(agent_id, agent.name, current_user)


@router.post("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_prompt_configuration(
    agent_id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Save prompt configuration for an agent."""
    agent = await get_agent_by_id(agent_id)
    return await _save_and_persist(agent_id, agent.name, request, current_user)


@router.put("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def update_prompt_configuration(
    agent_id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Update prompt configuration for an agent."""
    return await save_prompt_configuration(agent_id, request, current_user)


@router.delete("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_prompt_configuration(
    agent_id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Reset agent prompt configuration to defaults."""
    agent = await get_agent_by_id(agent_id)
    await _reset_config(agent_id, current_user)
    return _get_default_config(agent.name)


@router.post("/{agent_id}/prompts/preview")
async def get_prompt_preview(agent_id: str, request: PromptConfigurationRequest):
    """Generate prompt preview."""
    agent = await get_agent_by_id(agent_id)
    return build_prompt_preview(
        agent_name=agent.name,
        selected_blocks=request.selected_blocks,
        include_datetime=request.include_datetime,
        custom_instructions=request.custom_instructions,
        block_overrides=request.block_overrides,
        custom_blocks=request.custom_blocks,
        block_order=request.block_order,
        agent_instance=agent,
    )


@router.post("/{agent_id}/prompts/full-preview", response_model=SystemPromptPreviewResponse)
async def preview_system_prompt(
    request: SystemPromptPreviewRequest,
    agent_id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get the complete, finalized system prompt for an agent, including all
    dynamic context from attachments and knowledge bases.
    """
    try:
        agent = await get_agent_by_id(agent_id)

        # --- This logic is adapted from the chat_with_agent endpoint ---

        enhanced_message = request.message
        file_contents = []

        # 1. Handle file attachments
        if request.attachment_ids:
            attachment_results = await asyncio.gather(
                *(get_attachment_content(fid, tenant=current_user.tenant_name) for fid in request.attachment_ids),
                return_exceptions=True,
            )
            for file_id, result in zip(request.attachment_ids, attachment_results, strict=True):
                if isinstance(result, Exception):
                    raise result
                if result is None:
                    raise HTTPException(status_code=400, detail=f"Attachment not found: {file_id}")
                file_contents.append(result)

            if file_contents:
                enhanced_content = create_vision_message(request.message, file_contents, False, "auto")
                if isinstance(enhanced_content, str):
                    enhanced_message = enhanced_content
                else:
                    enhanced_message = _extract_text_parts_from_vision_content(enhanced_content)

        # 2. Handle knowledge base search
        kb_results = None
        if request.knowledge_base_ids:
            search_result = await search_knowledge_bases_by_ids(
                query=request.message,
                kb_ids=request.knowledge_base_ids,
                limit=DEFAULT_RETRIEVAL_TOP_K,
                search_type="hybrid",
                similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
            )
            if search_result.get("results") and search_result["total_results"] > 0:
                kb_results = search_result

        # 3. Combine contexts into final message (shared packing)
        final_context_message = ""
        if kb_results or file_contents:
            packed = build_llm_input_with_context_tags(
                message=enhanced_message,
                kb_results=kb_results,
                file_contents=file_contents,
            )
            final_context_message = packed.llm_input
        else:
            final_context_message = enhanced_message

        # 4. Get the base system prompt (including per-user personalization)
        settings_service = await get_settings_service()
        user_settings = await settings_service.get_settings(
            user_id=current_user.auth0_user_id,
        )
        request_context: dict[str, Any] = {
            "user_name": current_user.name,
            "user_email": current_user.email,
        }
        personalization = user_settings.get("personalization", {})
        if isinstance(personalization, dict):
            request_context["personalization"] = {
                "baseStyleTone": personalization.get("baseStyleTone", "default"),
                "customInstructions": personalization.get("customInstructions", ""),
                "aboutUser": personalization.get("aboutUser", ""),
            }

        system_messages = agent._build_system_messages(request_context=request_context)
        base_system_prompt = "\n\n".join([m.get("content", "") for m in system_messages if isinstance(m, dict)]).strip()

        # 5. Combine base prompt with dynamic context
        # We place the dynamic context *after* the main system prompt.
        final_prompt = base_system_prompt
        if final_context_message:
            final_prompt += "\n\n" + final_context_message

        estimated_tokens = litellm.token_counter(model=DEFAULT_AGENT_LLM_MODEL, text=final_prompt)

        return SystemPromptPreviewResponse(system_prompt=final_prompt, tokens_estimated=estimated_tokens)

    except HTTPException:
        raise
    except (RuntimeError, OSError):
        logger.error("Error previewing system prompt for agent %s", agent_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to preview system prompt") from None


@router.post("/{agent_id}/prompts/validate")
async def validate_prompt_config(agent_id: str, request: PromptConfigurationRequest):
    """Validate prompt configuration."""
    agent = await get_agent_by_id(agent_id)
    return validate_prompt_configuration(agent.name, {"selected_blocks": request.selected_blocks})


@router.get("/{agent_id}/prompts/blocks/{block_id}")
async def get_prompt_block_details(agent_id: str, block_id: str):
    """Get detailed information about a specific prompt block."""
    agent = await get_agent_by_id(agent_id)
    details = get_block_details(block_id, agent.name)
    if not details:
        raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
    return details


@router.post("/{agent_id}/prompts/analyze")
async def analyze_prompt_configuration(agent_id: str, request: PromptConfigurationRequest):
    """Analyze a prompt configuration to determine dynamic vs static content."""
    agent = await get_agent_by_id(agent_id)

    builder = PromptBuilder(agent.name)
    builder.include_datetime = request.include_datetime
    builder.custom_instructions = request.custom_instructions

    if request.block_overrides:
        builder.block_overrides = request.block_overrides
    if request.custom_blocks:
        builder.custom_blocks = request.custom_blocks
    if hasattr(request, "block_order") and request.block_order:
        builder.block_order = request.block_order

    for block_id in builder.blocks:
        builder.blocks[block_id].enabled = block_id in request.selected_blocks

    result = builder.build()

    return {
        "agent_id": agent_id,
        "configuration_summary": {
            "total_blocks": len(request.selected_blocks),
            "datetime_enabled": request.include_datetime,
            "has_custom_instructions": bool(request.custom_instructions),
        },
        "estimated_tokens": result.token_count,
        "build_timestamp": result.metadata.get("build_timestamp"),
    }


# =============================================================================
# SUB-AGENT ENDPOINTS
# =============================================================================


@router.get(
    "/{agent_id}/subagents/{subagent_id}/prompts/blocks",
    response_model=PromptBlocksResponse,
)
async def get_subagent_prompt_blocks(agent_id: str, subagent_id: str):
    """Get available prompt blocks for a sub-agent."""
    agent = await get_agent_by_id(agent_id)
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


@router.get("/{agent_id}/subagents/{subagent_id}/prompts/blocks/{block_id}")
async def get_subagent_prompt_block_details(agent_id: str, subagent_id: str, block_id: str):
    """Get detailed information about a specific prompt block for a sub-agent."""
    agent = await get_agent_by_id(agent_id)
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
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def get_subagent_prompt_configuration(
    agent_id: str,
    subagent_id: str,
    current_user: Auth0User = Depends(get_current_user),
):
    """Get current prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(agent_id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    return await _load_config(f"{agent_id}:{subagent_id}", sub_agent.name, current_user)


@router.post(
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def save_subagent_prompt_configuration(
    agent_id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Save prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(agent_id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    config_key = f"{agent_id}:{subagent_id}"
    return await _save_and_persist(config_key, sub_agent.name, request, current_user)


@router.put(
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def update_subagent_prompt_configuration(
    agent_id: str,
    subagent_id: str,
    request: PromptConfigurationRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Update prompt configuration for a sub-agent."""
    return await save_subagent_prompt_configuration(agent_id, subagent_id, request, current_user)


@router.delete(
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def reset_subagent_prompt_configuration(
    agent_id: str,
    subagent_id: str,
    current_user: Auth0User = Depends(get_current_user),
):
    """Reset sub-agent prompt configuration to defaults."""
    agent = await get_agent_by_id(agent_id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    await _reset_config(f"{agent_id}:{subagent_id}", current_user)
    return _get_default_config(sub_agent.name)


@router.post("/{agent_id}/subagents/{subagent_id}/prompts/preview")
async def get_subagent_prompt_preview(agent_id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Generate prompt preview for a sub-agent."""
    agent = await get_agent_by_id(agent_id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    return build_prompt_preview(
        agent_name=sub_agent.name,
        selected_blocks=request.selected_blocks,
        include_datetime=request.include_datetime,
        custom_instructions=request.custom_instructions,
        block_overrides=request.block_overrides,
        custom_blocks=request.custom_blocks,
        block_order=request.block_order,
        agent_instance=sub_agent,
    )
