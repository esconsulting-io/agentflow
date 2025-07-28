"""
API functions for frontend interaction with the prompt system.

This module provides functions that can be called from API endpoints
to support the frontend's drag-and-drop prompt building interface.
"""

from typing import List, Dict, Any, Optional
from .builder.prompt_builder import PromptBuilder
from .builder.registry import AgentRegistry
from .models.builder_models import PromptBlockMetadata, PromptAssemblyResult


def list_prompt_blocks(agent_name: Optional[str] = None) -> List[PromptBlockMetadata]:
    """
    List all available prompt blocks with metadata for frontend display.
    
    Args:
        agent_name: Optional agent name to get agent-specific blocks
        
    Returns:
        List of prompt block metadata
    """
    # Create a builder to get all available blocks
    builder = PromptBuilder(agent_name or "default")
    return builder.list_blocks()


def get_agent_defaults(agent_name: str) -> Dict[str, Any]:
    """
    Get default configuration for an agent.
    
    Args:
        agent_name: Name of the agent
        
    Returns:
        Dictionary with agent defaults and metadata
    """
    defaults = AgentRegistry.get_defaults(agent_name)
    all_block_ids = AgentRegistry.get_all_block_ids(agent_name)
    
    return {
        "agent_name": agent_name,
        "defaults": defaults,
        "all_blocks": all_block_ids,
        "available_agents": AgentRegistry.list_agents()
    }


def build_prompt_preview(
    agent_name: str,
    selected_blocks: List[str],
    include_datetime: bool = True,
    include_tools: bool = True,
    custom_instructions: Optional[str] = None
) -> Dict[str, Any]:
    """
    Build a prompt preview for the frontend.
    
    Args:
        agent_name: Name of the agent
        selected_blocks: List of block IDs to include
        include_datetime: Whether to include datetime context
        include_tools: Whether to include tool information
        custom_instructions: Custom instructions to append
        
    Returns:
        Dictionary with prompt preview and metadata
    """
    # Create builder
    builder = PromptBuilder(agent_name)
    
    # Enable only selected blocks
    for block_id in builder.blocks:
        builder.blocks[block_id].enabled = block_id in selected_blocks
    
    # Configure options
    builder.set_datetime(include_datetime)
    builder.set_tools(include_tools)
    
    if custom_instructions:
        builder.set_custom_instructions(custom_instructions)
    
    # Build preview (without tool manager for preview)
    result = builder.build(tool_manager=None)
    
    return {
        "preview": result.preview(max_length=2000),
        "full_prompt": result.prompt,
        "blocks_used": result.blocks_used,
        "estimated_tokens": result.tokens_estimated,
        "metadata": result.metadata
    }


def validate_prompt_configuration(
    agent_name: str,
    blocks_config: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Validate a prompt configuration.
    
    Args:
        agent_name: Name of the agent
        blocks_config: Configuration dictionary
        
    Returns:
        Validation result with any errors or warnings
    """
    errors = []
    warnings = []
    
    # Check if agent exists
    if agent_name not in AgentRegistry.list_agents():
        warnings.append(f"Agent '{agent_name}' not in registry, using default configuration")
    
    # Check block dependencies (simplified validation)
    selected_blocks = blocks_config.get("selected_blocks", [])
    if not selected_blocks:
        errors.append("No blocks selected")
    
    # Check for required core blocks
    core_blocks = ["role", "communication"]
    missing_core = [block for block in core_blocks if block not in selected_blocks]
    if missing_core:
        warnings.append(f"Missing recommended core blocks: {missing_core}")
    
    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings
    }


def export_prompt_configuration(
    agent_name: str,
    builder_config: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Export a prompt configuration for saving/sharing.
    
    Args:
        agent_name: Name of the agent
        builder_config: Builder configuration
        
    Returns:
        Exportable configuration dictionary
    """
    return {
        "version": "1.0",
        "agent_name": agent_name,
        "config": builder_config,
        "metadata": {
            "created_at": None,  # Could add timestamp
            "created_by": None,  # Could add user info
        }
    }


def import_prompt_configuration(
    config_data: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Import a prompt configuration.
    
    Args:
        config_data: Configuration data to import
        
    Returns:
        Import result with success/error status
    """
    try:
        version = config_data.get("version", "unknown")
        agent_name = config_data.get("agent_name")
        config = config_data.get("config", {})
        
        if not agent_name:
            return {"success": False, "error": "Missing agent_name in configuration"}
        
        # Validate configuration
        validation = validate_prompt_configuration(agent_name, config)
        
        return {
            "success": validation["valid"],
            "agent_name": agent_name,
            "config": config,
            "validation": validation,
            "version": version
        }
        
    except Exception as e:
        return {"success": False, "error": f"Failed to import configuration: {str(e)}"}


def get_block_details(block_id: str, agent_name: str = "default") -> Optional[Dict[str, Any]]:
    """
    Get detailed information about a specific block.
    
    Args:
        block_id: ID of the block
        agent_name: Agent context for the block
        
    Returns:
        Block details or None if not found
    """
    builder = PromptBuilder(agent_name)
    
    if block_id not in builder.blocks:
        return None
    
    block = builder.blocks[block_id]
    
    # Try to render the block to get actual content
    try:
        rendered_content = builder._render_block(block)
    except Exception:
        rendered_content = block.content or "Could not render content"
    
    return {
        "id": block.id,
        "name": block.name,
        "category": block.category,
        "type": block.block_type,
        "description": block.description,
        "content": rendered_content,
        "tags": block.tags,
        "priority": block.priority,
        "enabled": block.enabled,
        "dependencies": block.dependencies
    } 