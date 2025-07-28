"""
Prompt Configuration Endpoints.

Simple endpoints for managing agent prompt configurations using the existing
modular prompt system.
"""

from typing import Dict, Any, List
from fastapi import APIRouter, HTTPException, Path
from datetime import datetime

from .shared import (
    PromptConfigurationRequest, PromptConfigurationResponse, PromptBlocksResponse,
    get_agent_by_id, logger
)

# Import existing prompt system functions
from framework.prompts.api import (
    list_prompt_blocks, get_agent_defaults, build_prompt_preview,
    validate_prompt_configuration, get_block_details
)

# Create router
router = APIRouter(prefix="/agent", tags=["prompt-configuration"])

# In-memory storage for saved configurations (TODO: Replace with persistent storage)
_saved_configurations: Dict[str, Dict[str, Any]] = {}

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def _get_default_blocks(agent_name: str) -> List[str]:
    """Extract all default blocks for an agent."""
    defaults_data = get_agent_defaults(agent_name)
    defaults = defaults_data.get("defaults", {})
    return (defaults.get("core", []) + 
            defaults.get("capabilities", []) + 
            defaults.get("execution", []) + 
            defaults.get("context", []))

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
            last_updated=config.get("last_updated")
        )
    
    # Return defaults
    return PromptConfigurationResponse(
        agent_name=agent_name,
        selected_blocks=_get_default_blocks(agent_name),
        include_datetime=True,
        include_tools=True,
        custom_instructions=None,
        last_updated=None
    )

def _save_config(config_key: str, agent_name: str, request: PromptConfigurationRequest) -> PromptConfigurationResponse:
    """Save configuration and return response."""
    # Validate first
    validation = validate_prompt_configuration(agent_name, {
        "selected_blocks": request.selected_blocks
    })
    
    if not validation["valid"]:
        raise HTTPException(
            status_code=400, 
            detail=f"Invalid configuration: {validation['errors']}"
        )
    
    # Save configuration
    timestamp = datetime.utcnow().isoformat()
    _saved_configurations[config_key] = {
        "selected_blocks": request.selected_blocks,
        "include_datetime": request.include_datetime,
        "include_tools": request.include_tools,
        "custom_instructions": request.custom_instructions,
        "last_updated": timestamp
    }
    
    return PromptConfigurationResponse(
        agent_name=agent_name,
        selected_blocks=request.selected_blocks,
        include_datetime=request.include_datetime,
        include_tools=request.include_tools,
        custom_instructions=request.custom_instructions,
        last_updated=timestamp
    )

# =============================================================================
# AGENT ENDPOINTS
# =============================================================================

@router.get("/{agent_id}/prompts/blocks", response_model=PromptBlocksResponse)
async def get_prompt_blocks(agent_id: str = Path(..., description="The agent ID")):
    """Get available prompt blocks for an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        blocks_metadata = list_prompt_blocks(agent.name)
        defaults_data = get_agent_defaults(agent.name)
        
        # Convert to dict for JSON serialization 
        blocks_dict = [block.dict() for block in blocks_metadata]
        categories = list(set(block.category for block in blocks_metadata))
        
        return PromptBlocksResponse(
            blocks=blocks_dict,
            agent_defaults=_get_default_blocks(agent.name),
            available_categories=sorted(categories)
        )
    except Exception as e:
        logger.error(f"Error getting prompt blocks for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def get_prompt_configuration(agent_id: str = Path(..., description="The agent ID")):
    """Get current prompt configuration for an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        return _get_saved_config(agent_id, agent.name)
    except Exception as e:
        logger.error(f"Error getting prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_prompt_configuration(agent_id: str, request: PromptConfigurationRequest):
    """Save prompt configuration for an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        return _save_config(agent_id, agent.name, request)
    except Exception as e:
        logger.error(f"Error saving prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.put("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def update_prompt_configuration(agent_id: str, request: PromptConfigurationRequest):
    """Update prompt configuration for an agent."""
    return await save_prompt_configuration(agent_id, request)

@router.delete("/{agent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_prompt_configuration(agent_id: str = Path(..., description="The agent ID")):
    """Reset agent prompt configuration to defaults."""
    try:
        agent = get_agent_by_id(agent_id)
        if agent_id in _saved_configurations:
            del _saved_configurations[agent_id]
        return _get_saved_config(agent_id, agent.name)  # Returns defaults
    except Exception as e:
        logger.error(f"Error resetting prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/prompts/preview")
async def get_prompt_preview(agent_id: str, request: PromptConfigurationRequest):
    """Generate prompt preview."""
    try:
        agent = get_agent_by_id(agent_id)
        return build_prompt_preview(
            agent_name=agent.name,
            selected_blocks=request.selected_blocks,
            include_datetime=request.include_datetime,
            include_tools=request.include_tools,
            custom_instructions=request.custom_instructions
        )
    except Exception as e:
        logger.error(f"Error generating prompt preview for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/prompts/validate")
async def validate_prompt_config(agent_id: str, request: PromptConfigurationRequest):
    """Validate prompt configuration."""
    try:
        agent = get_agent_by_id(agent_id)
        return validate_prompt_configuration(agent.name, {
            "selected_blocks": request.selected_blocks
        })
    except Exception as e:
        logger.error(f"Error validating prompt configuration for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/prompts/blocks/{block_id}")
async def get_prompt_block_details(agent_id: str, block_id: str):
    """Get detailed information about a specific prompt block."""
    try:
        agent = get_agent_by_id(agent_id)
        details = get_block_details(block_id, agent.name)
        if not details:
            raise HTTPException(status_code=404, detail=f"Block '{block_id}' not found")
        return details
    except Exception as e:
        logger.error(f"Error getting block details for {block_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================================
# SUB-AGENT ENDPOINTS
# =============================================================================

@router.get("/{agent_id}/subagents/{subagent_id}/prompts/blocks", response_model=PromptBlocksResponse)
async def get_subagent_prompt_blocks(agent_id: str, subagent_id: str):
    """Get available prompt blocks for a sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        blocks_metadata = list_prompt_blocks(sub_agent.name)
        blocks_dict = [block.dict() for block in blocks_metadata]
        categories = list(set(block.category for block in blocks_metadata))
        
        return PromptBlocksResponse(
            blocks=blocks_dict,
            agent_defaults=_get_default_blocks(sub_agent.name),
            available_categories=sorted(categories)
        )
    except Exception as e:
        logger.error(f"Error getting prompt blocks for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/subagents/{subagent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def get_subagent_prompt_configuration(agent_id: str, subagent_id: str):
    """Get current prompt configuration for a sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        config_key = f"{agent_id}:{subagent_id}"
        return _get_saved_config(config_key, sub_agent.name)
    except Exception as e:
        logger.error(f"Error getting prompt configuration for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/subagents/{subagent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def save_subagent_prompt_configuration(agent_id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Save prompt configuration for a sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        config_key = f"{agent_id}:{subagent_id}"
        return _save_config(config_key, sub_agent.name, request)
    except Exception as e:
        logger.error(f"Error saving prompt configuration for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.put("/{agent_id}/subagents/{subagent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def update_subagent_prompt_configuration(agent_id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Update prompt configuration for a sub-agent."""
    return await save_subagent_prompt_configuration(agent_id, subagent_id, request)

@router.delete("/{agent_id}/subagents/{subagent_id}/prompts/config", response_model=PromptConfigurationResponse)
async def reset_subagent_prompt_configuration(agent_id: str, subagent_id: str):
    """Reset sub-agent prompt configuration to defaults."""
    try:
        agent = get_agent_by_id(agent_id)
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        config_key = f"{agent_id}:{subagent_id}"
        if config_key in _saved_configurations:
            del _saved_configurations[config_key]
        return _get_saved_config(config_key, sub_agent.name)  # Returns defaults
    except Exception as e:
        logger.error(f"Error resetting prompt configuration for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/subagents/{subagent_id}/prompts/preview")
async def get_subagent_prompt_preview(agent_id: str, subagent_id: str, request: PromptConfigurationRequest):
    """Generate prompt preview for a sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        return build_prompt_preview(
            agent_name=sub_agent.name,
            selected_blocks=request.selected_blocks,
            include_datetime=request.include_datetime,
            include_tools=request.include_tools,
            custom_instructions=request.custom_instructions
        )
    except Exception as e:
        logger.error(f"Error generating prompt preview for sub-agent {subagent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) 