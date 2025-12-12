"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

from datetime import datetime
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
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.prompts.api import (
    build_prompt_preview,
    get_agent_defaults,
    get_block_details,
    list_prompt_blocks,
    validate_prompt_configuration,
)
from framework.prompts.builder import PromptBuilder
from framework.prompts.formatters import (
    format_documents,
    format_file_documents as format_file_documents_for_context,
)
from framework.prompts.templates import (
    COMBINED_CONTEXT_PROMPT,
    RETRIEVAL_CONTEXT_PROMPT,
)
from framework.vision import create_vision_message
from tools.internal.retrieval import search_knowledge_bases

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["prompt-configuration"],
    dependencies=[Depends(get_current_user)]
)

# In-memory storage for saved configurations (TODO: Replace with persistent storage)
_saved_configurations: dict[str, dict[str, Any]] = {}

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def _extract_text_parts_from_vision_content(enhanced_content: list[dict[str, Any]]) -> str:
    """Extract text parts from vision message content."""
    text_parts = [
        p["text"] for p in enhanced_content if isinstance(p, dict) and p.get("type") == "text"
    ]
    return "\n".join(text_parts)


def _get_default_blocks(agent_name: str) -> list[str]:
    """Extract all default blocks for an agent."""
    defaults_data = get_agent_defaults(agent_name)
    defaults = defaults_data.get("defaults", {})
    return (
        defaults.get("core", [])
        + defaults.get("capabilities", [])
        + defaults.get("execution", [])
        + defaults.get("context", [])
    )


def _get_saved_config(config_key: str, agent_name: str) -> PromptConfigurationResponse:
    """Get saved or default configuration."""
    if config_key in _saved_configurations:
        config = _saved_configurations[config_key]
        return PromptConfigurationResponse(
            agent_name=agent_name,
            selected_blocks=config["selected_blocks"],
            include_datetime=config["include_datetime"],
            custom_instructions=config.get("custom_instructions"),
            block_overrides=config.get("block_overrides"),
            custom_blocks=config.get("custom_blocks"),
            block_order=config.get("block_order"),
            last_updated=config.get("last_updated"),
        )

    # Return defaults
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


def _save_config(config_key: str, agent_name: str, request: PromptConfigurationRequest) -> PromptConfigurationResponse:
    """Save configuration and return response."""
    # Validate first
    validation = validate_prompt_configuration(agent_name, {"selected_blocks": request.selected_blocks})

    if not validation["valid"]:
        raise HTTPException(status_code=400, detail=f"Invalid configuration: {validation['errors']}")

    # Save configuration
    timestamp = datetime.utcnow().isoformat()
    _saved_configurations[config_key] = {
        "selected_blocks": request.selected_blocks,
        "include_datetime": request.include_datetime,
        "custom_instructions": request.custom_instructions,
        "block_overrides": request.block_overrides,
        "custom_blocks": request.custom_blocks,
        "block_order": request.block_order,
        "last_updated": timestamp,
    }

    return PromptConfigurationResponse(
        agent_name=agent_name,
        selected_blocks=request.selected_blocks,
        include_datetime=request.include_datetime,
        custom_instructions=request.custom_instructions,
        block_overrides=request.block_overrides,
        custom_blocks=request.custom_blocks,
        block_order=request.block_order,
        last_updated=timestamp,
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
async def get_prompt_configuration(agent_id: str = Path(..., description="The agent ID")):
    """Get current prompt configuration for an agent."""
    agent = await get_agent_by_id(agent_id)
    return _get_saved_config(agent_id, agent.name)


@router.post("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_prompt_configuration(agent_id: str, request: PromptConfigurationRequest):
    """Save prompt configuration for an agent."""
    agent = await get_agent_by_id(agent_id)
    return _save_config(agent_id, agent.name, request)


@router.put("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def update_prompt_configuration(agent_id: str, request: PromptConfigurationRequest):
    """Update prompt configuration for an agent."""
    return await save_prompt_configuration(agent_id, request)


@router.delete("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_prompt_configuration(agent_id: str = Path(..., description="The agent ID")):
    """Reset agent prompt configuration to defaults."""
    agent = await get_agent_by_id(agent_id)
    if agent_id in _saved_configurations:
        del _saved_configurations[agent_id]
    return _get_saved_config(agent_id, agent.name)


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
            for file_id in request.attachment_ids:
                file_content = await get_attachment_content(file_id)
                if file_content:
                    file_contents.append(file_content)

            if file_contents:
                enhanced_content = create_vision_message(request.message, file_contents, False, "auto")
                if isinstance(enhanced_content, str):
                    enhanced_message = enhanced_content
                else:
                    enhanced_message = _extract_text_parts_from_vision_content(enhanced_content)

        # 2. Handle knowledge base search
        kb_results = None
        if request.knowledge_base_ids:
            search_result = await search_knowledge_bases(
                query=request.message,
                top_k=DEFAULT_RETRIEVAL_TOP_K,
                search_type="hybrid",
                similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                kb_filter=request.knowledge_base_ids,
            )
            if search_result.get("results") and search_result["total_results"] > 0:
                kb_results = search_result

        # 3. Combine contexts into final message
        final_context_message = ""
        if file_contents and kb_results:


            kb_formatted_results = []
            kb_sources = set()
            for result in kb_results["results"]:
                chunk = result.get("chunk", {})
                kb_formatted_results.append(
                    {
                        "content": chunk.get("content", ""),
                        "source": f"{result.get('kb_name', 'Unknown KB')}: {chunk.get('source_file', 'unknown')}",
                    }
                )
                kb_sources.add(result.get("kb_name", "Unknown KB"))

            formatted_kb_documents = format_documents(kb_formatted_results)
            formatted_file_documents = format_file_documents_for_context(file_contents)

            final_context_message = COMBINED_CONTEXT_PROMPT.format(
                kb_source_count=len(kb_sources),
                kb_doc_count=kb_results["total_results"],
                formatted_kb_documents=formatted_kb_documents,
                file_count=len(file_contents),
                formatted_file_documents=formatted_file_documents,
                user_message=request.message,
            )
        elif kb_results:
            formatted_results = []
            kb_sources = set()
            for result in kb_results["results"]:
                chunk = result.get("chunk", {})
                formatted_results.append(
                    {
                        "content": chunk.get("content", ""),
                        "source": f"{result.get('kb_name', 'Unknown KB')}: {chunk.get('source_file', 'unknown')}",
                    }
                )
                kb_sources.add(result.get("kb_name", "Unknown KB"))

            formatted_documents = format_documents(formatted_results)
            final_context_message = RETRIEVAL_CONTEXT_PROMPT.format(
                source_count=len(kb_sources),
                doc_count=kb_results["total_results"],
                formatted_documents=formatted_documents,
            )
        elif file_contents:
            final_context_message = enhanced_message

        # 4. Get the base system prompt
        base_system_prompt = agent.system_prompt

        # 5. Combine base prompt with dynamic context
        # We place the dynamic context *after* the main system prompt.
        final_prompt = base_system_prompt
        if final_context_message:
            final_prompt += "\n\n" + final_context_message

        estimated_tokens = litellm.token_counter(model=DEFAULT_AGENT_LLM_MODEL, text=final_prompt)

        return SystemPromptPreviewResponse(system_prompt=final_prompt, tokens_estimated=estimated_tokens)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing system prompt for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
async def get_subagent_prompt_configuration(agent_id: str, subagent_id: str):
    """Get current prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(agent_id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    config_key = f"{agent_id}:{subagent_id}"
    return _get_saved_config(config_key, sub_agent.name)


@router.post(
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def save_subagent_prompt_configuration(agent_id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Save prompt configuration for a sub-agent."""
    agent = await get_agent_by_id(agent_id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    config_key = f"{agent_id}:{subagent_id}"
    return _save_config(config_key, sub_agent.name, request)


@router.put(
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def update_subagent_prompt_configuration(agent_id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Update prompt configuration for a sub-agent."""
    return await save_subagent_prompt_configuration(agent_id, subagent_id, request)


@router.delete(
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def reset_subagent_prompt_configuration(agent_id: str, subagent_id: str):
    """Reset sub-agent prompt configuration to defaults."""
    agent = await get_agent_by_id(agent_id)
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

    config_key = f"{agent_id}:{subagent_id}"
    if config_key in _saved_configurations:
        del _saved_configurations[config_key]
    return _get_saved_config(config_key, sub_agent.name)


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
