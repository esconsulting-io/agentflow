"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Path

from app.endpoints.shared import (
    PromptBlocksResponse,
    PromptConfigurationRequest,
    PromptConfigurationResponse,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
    get_agent_by_id,
    logger,
)

# Import existing prompt system functions
from framework.prompts.api import (
    build_prompt_preview,
    get_agent_defaults,
    get_block_details,
    list_prompt_blocks,
    validate_prompt_configuration,
)

# Create router
router = APIRouter(prefix="/agent", tags=["prompt-configuration"])

# In-memory storage for saved configurations (TODO: Replace with persistent storage)
_saved_configurations: dict[str, dict[str, Any]] = {}

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


async def get_sub_agent_by_id(agent, subagent_id: str):
    """
    Get sub-agent by ID, supporting both database-driven and in-memory architectures.

    Args:
        agent: Parent agent instance
        subagent_id: Sub-agent ID (UUID) or name

    Returns:
        Sub-agent instance or None if not found
    """
    # Database-driven architecture: use async lazy loading
    if hasattr(agent, "get_sub_agent"):
        sub_agent = await agent.get_sub_agent(subagent_id)
        if sub_agent:
            return sub_agent

    # Fallback to sync method for old architecture or cache lookup
    return agent.get_sub_agent_by_identifier(subagent_id)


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
            include_tools=config["include_tools"],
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
        include_tools=True,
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
        "include_tools": request.include_tools,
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
        include_tools=request.include_tools,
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
    try:
        agent = await get_agent_by_id(agent_id)
        blocks_metadata = list_prompt_blocks(agent.name)
        get_agent_defaults(agent.name)

        # Convert to dict for JSON serialization
        blocks_dict = [block.dict() for block in blocks_metadata]
        categories = list({block.category for block in blocks_metadata})

        return PromptBlocksResponse(
            blocks=blocks_dict,
            agent_defaults=_get_default_blocks(agent.name),
            available_categories=sorted(categories),
        )
    except Exception as e:
        logger.error(f"Error getting prompt blocks for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def get_prompt_configuration(
    agent_id: str = Path(..., description="The agent ID"),
):
    """Get current prompt configuration for an agent."""
    try:
        agent = await get_agent_by_id(agent_id)
        return _get_saved_config(agent_id, agent.name)
    except Exception as e:
        logger.error(f"Error getting prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_prompt_configuration(agent_id: str, request: PromptConfigurationRequest):
    """Save prompt configuration for an agent."""
    try:
        agent = await get_agent_by_id(agent_id)
        return _save_config(agent_id, agent.name, request)
    except Exception as e:
        logger.error(f"Error saving prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.put("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def update_prompt_configuration(agent_id: str, request: PromptConfigurationRequest):
    """Update prompt configuration for an agent."""
    return await save_prompt_configuration(agent_id, request)


@router.delete("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_prompt_configuration(
    agent_id: str = Path(..., description="The agent ID"),
):
    """Reset agent prompt configuration to defaults."""
    try:
        agent = await get_agent_by_id(agent_id)
        if agent_id in _saved_configurations:
            del _saved_configurations[agent_id]
        return _get_saved_config(agent_id, agent.name)  # Returns defaults
    except Exception as e:
        logger.error(f"Error resetting prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post("/{agent_id}/prompts/preview")
async def get_prompt_preview(agent_id: str, request: PromptConfigurationRequest):
    """Generate prompt preview."""
    try:
        agent = await get_agent_by_id(agent_id)
        return build_prompt_preview(
            agent_name=agent.name,
            selected_blocks=request.selected_blocks,
            include_datetime=request.include_datetime,
            include_tools=request.include_tools,
            custom_instructions=request.custom_instructions,
            block_overrides=request.block_overrides,
            custom_blocks=request.custom_blocks,
            block_order=request.block_order,
            agent_instance=agent,
        )
    except HTTPException as e:
        if e.status_code == 404:
            logger.error(f"Agent {agent_id} not found - this may be due to server restart with stale frontend IDs")
            raise HTTPException(
                status_code=404,
                detail=f"Agent '{agent_id}' not found. This may be due to a server restart. Please refresh the page to get updated agent information.",
            )
        else:
            raise e
    except Exception as e:
        logger.error(f"Error generating prompt preview for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
            from app.endpoints.execution import (
                create_vision_message,
                extract_text_parts_from_vision_content,
                get_attachment_content,
            )

            for file_id in request.attachment_ids:
                file_content = await get_attachment_content(file_id)
                if file_content:
                    file_contents.append(file_content)

            if file_contents:
                enhanced_content = create_vision_message(request.message, file_contents, False, "auto")
                if isinstance(enhanced_content, str):
                    enhanced_message = enhanced_content
                else:
                    enhanced_message = extract_text_parts_from_vision_content(enhanced_content)

        # 2. Handle knowledge base search
        kb_results = None
        if request.knowledge_base_ids:
            from config.settings import (
                DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                DEFAULT_RETRIEVAL_TOP_K,
            )
            from tools.internal.retrieval import search_knowledge_bases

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
            from framework.prompts.system_prompts import (
                DEFAULT_COMBINED_CONTEXT_PROMPT,
                format_documents,
                format_file_documents_for_context,
            )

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

            final_context_message = DEFAULT_COMBINED_CONTEXT_PROMPT.format(
                kb_source_count=len(kb_sources),
                kb_doc_count=kb_results["total_results"],
                formatted_kb_documents=formatted_kb_documents,
                file_count=len(file_contents),
                formatted_file_documents=formatted_file_documents,
                user_message=request.message,
            )
        elif kb_results:
            from framework.prompts.system_prompts import (
                DEFAULT_RETRIEVAL_CONTEXT_PROMPT,
                format_documents,
            )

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
            final_context_message = DEFAULT_RETRIEVAL_CONTEXT_PROMPT.format(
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

        import litellm
        from config.settings import DEFAULT_AGENT_LLM_MODEL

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
    try:
        agent = await get_agent_by_id(agent_id)
        return validate_prompt_configuration(agent.name, {"selected_blocks": request.selected_blocks})
    except Exception as e:
        logger.error(f"Error validating prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/{agent_id}/prompts/blocks/{block_id}")
async def get_prompt_block_details(agent_id: str, block_id: str):
    """Get detailed information about a specific prompt block."""
    try:
        agent = await get_agent_by_id(agent_id)
        details = get_block_details(block_id, agent.name)
        if not details:
            raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
        return details
    except Exception as e:
        logger.error(f"Error getting block details for {block_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post("/{agent_id}/prompts/analyze")
async def analyze_prompt_configuration(agent_id: str, request: PromptConfigurationRequest):
    """Analyze a prompt configuration to determine dynamic vs static content."""
    try:
        agent = await get_agent_by_id(agent_id)

        # Create a prompt builder with the specified configuration
        from framework.prompts.builder.prompt_builder import PromptBuilder

        builder = PromptBuilder(agent.name)

        # Configure the builder based on the request
        builder.include_datetime = request.include_datetime
        builder.include_tools = request.include_tools
        builder.custom_instructions = request.custom_instructions

        if request.block_overrides:
            builder.block_overrides = request.block_overrides
        if request.custom_blocks:
            builder.custom_blocks = request.custom_blocks
        if hasattr(request, "block_order") and request.block_order:
            builder.block_order = request.block_order

        # Enable only the selected blocks
        for block_id in builder.blocks:
            builder.blocks[block_id].enabled = block_id in request.selected_blocks

        # Get tool manager for analysis
        tool_manager = None
        if hasattr(agent, "tool_manager"):
            tool_manager = agent.tool_manager

        # Build the prompt to get analysis
        result = builder.build(tool_manager=tool_manager)

        return {
            "agent_id": agent_id,
            "configuration_summary": {
                "total_blocks": len(request.selected_blocks),
                "datetime_enabled": request.include_datetime,
                "tools_enabled": request.include_tools,
                "has_custom_instructions": bool(request.custom_instructions),
                "has_block_overrides": bool(request.block_overrides),
                "has_custom_blocks": bool(request.custom_blocks),
            },
            "dynamic_content": result.metadata.get("dynamic_sections", {}),
            "static_content": result.metadata.get("static_sections", {}),
            "blocks_analysis": {
                "static_blocks": [
                    {
                        "id": block_id,
                        "name": builder.blocks[block_id].name,
                        "category": str(builder.blocks[block_id].category),
                        "type": "static",
                    }
                    for block_id in request.selected_blocks
                    if block_id in builder.blocks
                    and builder.blocks[block_id].block_type.value == "static"
                    and not builder.blocks[block_id].generator
                ],
                "dynamic_blocks": [
                    {
                        "id": block_id,
                        "name": builder.blocks[block_id].name,
                        "category": str(builder.blocks[block_id].category),
                        "type": "dynamic",
                        "generator": builder.blocks[block_id].generator,
                        "reason": (
                            "Has generator function" if builder.blocks[block_id].generator else "Marked as dynamic"
                        ),
                    }
                    for block_id in request.selected_blocks
                    if block_id in builder.blocks
                    and (builder.blocks[block_id].block_type.value == "dynamic" or builder.blocks[block_id].generator)
                ],
                "built_in_dynamic": [],
            },
            "variability_summary": {
                "has_time_dependent_content": request.include_datetime,
                "has_tool_dependent_content": request.include_tools,
                "has_user_dependent_content": bool(request.custom_instructions),
                "estimated_tokens": result.tokens_estimated,
                "build_timestamp": result.metadata.get("build_timestamp"),
            },
        }

    except Exception as e:
        logger.error(f"Error analyzing prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


# =============================================================================
# SUB-AGENT ENDPOINTS
# =============================================================================


@router.get(
    "/{agent_id}/subagents/{subagent_id}/prompts/blocks",
    response_model=PromptBlocksResponse,
)
async def get_subagent_prompt_blocks(agent_id: str, subagent_id: str):
    """Get available prompt blocks for a sub-agent."""
    try:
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
    except HTTPException:
        # Re-raise HTTP exceptions as-is
        raise
    except Exception as e:
        logger.error(f"Error getting prompt blocks for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/{agent_id}/subagents/{subagent_id}/prompts/blocks/{block_id}")
async def get_subagent_prompt_block_details(agent_id: str, subagent_id: str, block_id: str):
    """Get detailed information about a specific prompt block for a sub-agent."""
    try:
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
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting block details for sub-agent {subagent_id}, block {block_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get(
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def get_subagent_prompt_configuration(agent_id: str, subagent_id: str):
    """Get current prompt configuration for a sub-agent."""
    try:
        agent = await get_agent_by_id(agent_id)
        sub_agent = await get_sub_agent_by_id(agent, subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

        config_key = f"{agent_id}:{subagent_id}"
        return _get_saved_config(config_key, sub_agent.name)
    except Exception as e:
        logger.error(f"Error getting prompt configuration for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/{agent_id}/subagents/{subagent_id}/prompts/config",
    response_model=PromptConfigurationResponse,
)
async def save_subagent_prompt_configuration(agent_id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Save prompt configuration for a sub-agent."""
    try:
        agent = await get_agent_by_id(agent_id)
        sub_agent = await get_sub_agent_by_id(agent, subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

        config_key = f"{agent_id}:{subagent_id}"
        return _save_config(config_key, sub_agent.name, request)
    except Exception as e:
        logger.error(f"Error saving prompt configuration for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
    try:
        agent = await get_agent_by_id(agent_id)
        sub_agent = await get_sub_agent_by_id(agent, subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

        config_key = f"{agent_id}:{subagent_id}"
        if config_key in _saved_configurations:
            del _saved_configurations[config_key]
        return _get_saved_config(config_key, sub_agent.name)  # Returns defaults
    except Exception as e:
        logger.error(f"Error resetting prompt configuration for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post("/{agent_id}/subagents/{subagent_id}/prompts/preview")
async def get_subagent_prompt_preview(agent_id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Generate prompt preview for a sub-agent."""
    try:
        agent = await get_agent_by_id(agent_id)
        sub_agent = await get_sub_agent_by_id(agent, subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

        return build_prompt_preview(
            agent_name=sub_agent.name,
            selected_blocks=request.selected_blocks,
            include_datetime=request.include_datetime,
            include_tools=request.include_tools,
            custom_instructions=request.custom_instructions,
            block_overrides=request.block_overrides,
            custom_blocks=request.custom_blocks,
            block_order=request.block_order,
            agent_instance=sub_agent,
        )
    except HTTPException as e:
        if e.status_code == 404:
            logger.error(
                f"Agent {agent_id} or sub-agent {subagent_id} not found - this may be due to server restart with stale frontend IDs"
            )
            raise HTTPException(
                status_code=404,
                detail=f"Agent '{agent_id}' or sub-agent '{subagent_id}' not found. This may be due to a server restart. Please refresh the page to get updated agent information.",
            )
        else:
            raise e
    except Exception as e:
        logger.error(f"Error generating prompt preview for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e
