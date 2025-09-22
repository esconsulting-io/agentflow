"""
API functions for frontend interaction with the prompt system.

This module provides functions that can be called from API endpoints
to support the frontend's drag-and-drop prompt building interface.
"""

from typing import Any

from framework.logging.enhanced_logger import get_logger

from .builder.prompt_builder import PromptBuilder
from .builder.registry import get_agent_default_blocks
from .models.builder_models import PromptBlockMetadata

logger = get_logger()


def list_prompt_blocks(agent_name: str | None = None) -> list[PromptBlockMetadata]:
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


def get_agent_defaults(agent_name: str) -> dict[str, Any]:
    """
    Get default configuration for an agent.

    Args:
        agent_name: Name of the agent

    Returns:
        Dictionary with agent defaults and metadata
    """
    all_block_ids = get_agent_default_blocks(agent_name)

    from .builder.registry import list_all_agents

    return {
        "agent_name": agent_name,
        "all_blocks": all_block_ids,
        "available_agents": list_all_agents(),
    }


def build_prompt_preview(
    agent_name: str,
    selected_blocks: list[str],
    include_datetime: bool = True,
    include_tools: bool = True,
    custom_instructions: str | None = None,
    block_overrides: dict[str, dict[str, Any]] | None = None,
    custom_blocks: list[dict[str, Any]] | None = None,
    block_order: list[str] | None = None,
    agent_instance: Any | None = None,
) -> dict[str, Any]:
    """
    Build a prompt preview for the frontend.

    Args:
        agent_name: Name of the agent
        selected_blocks: List of block IDs to include
        include_datetime: Whether to include datetime context
        include_tools: Whether to include tool information
        custom_instructions: Custom instructions to append
        block_overrides: Modified block content
        custom_blocks: User-created blocks
        block_order: Explicit block ordering
        agent_instance: Optional agent instance for tool access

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

    # Configure enhanced features
    if block_overrides:
        builder.set_block_overrides(block_overrides)
    if custom_blocks:
        builder.set_custom_blocks(custom_blocks)
    if block_order:
        builder.set_block_order(block_order)

    if custom_instructions:
        builder.set_custom_instructions(custom_instructions)

    # Get tool manager from agent if available and tools are enabled
    tool_manager = None
    if include_tools and agent_instance:
        try:
            base_tool_manager = agent_instance.tool_manager

            # Wrap with filtered tool manager so prompt only lists callable tools per agent config
            class _FilteredToolManagerForPrompt:
                def __init__(self, base_tm, agent_ref):
                    self._base = base_tm
                    self._agent = agent_ref

                def list_tools(self, format: str = "openai"):
                    try:
                        tools = self._base.list_tools(format="openai")
                        from ..registry import global_tool_registry

                        filtered = []
                        for t in tools or []:
                            try:
                                if isinstance(t, dict) and t.get("type") == "function":
                                    fn = (
                                        t.get("function", {})
                                        if isinstance(t.get("function"), dict)
                                        else {}
                                    )
                                    name = fn.get("name")
                                    if (
                                        name
                                        and global_tool_registry.is_capability_tool(
                                            name
                                        )
                                    ):
                                        # Include only if enabled by agent config
                                        if getattr(
                                            self._agent.config, f"enable_{name}", False
                                        ):
                                            filtered.append(t)
                                        continue
                                filtered.append(t)
                            except Exception:
                                filtered.append(t)
                        return filtered
                    except Exception:
                        return self._base.list_tools(format="openai")

            tool_manager = _FilteredToolManagerForPrompt(
                base_tool_manager, agent_instance
            )
        except Exception as e:
            logger.warning(f"Failed to prepare filtered tool manager for prompt: {e}")

    # Build preview with tool manager if available
    result = builder.build(tool_manager=tool_manager)

    return {
        "preview": result.prompt,  # Show full prompt in preview for prompt builder
        "full_prompt": result.prompt,
        "blocks_used": result.blocks_used,
        "estimated_tokens": result.tokens_estimated,  # Include at top level for backward compatibility
        "metadata": {**result.metadata, "total_tokens": result.tokens_estimated},
        # Enhanced dynamic/static analysis
        "dynamic_analysis": {
            "dynamic_sections": result.metadata.get("dynamic_sections", {}),
            "static_sections": result.metadata.get("static_sections", {}),
            "summary": {
                "total_dynamic_sections": len(
                    result.metadata.get("dynamic_sections", {})
                ),
                "total_static_sections": len(
                    result.metadata.get("static_sections", {})
                ),
                "has_time_dependent_content": include_datetime,
                "has_tool_dependent_content": include_tools
                and tool_manager is not None,
                "has_user_content": bool(custom_instructions) or bool(custom_blocks),
                "variability_score": _calculate_variability_score(
                    result.metadata.get("dynamic_sections", {}),
                    include_datetime,
                    include_tools and tool_manager is not None,
                    bool(custom_instructions),
                ),
            },
        },
    }


def _calculate_variability_score(
    dynamic_sections: dict[str, Any],
    has_datetime: bool,
    has_tools: bool,
    has_custom: bool,
) -> float:
    """
    Calculate a variability score (0.0 to 1.0) indicating how much the prompt content changes.

    Args:
        dynamic_sections: Dictionary of dynamic sections
        has_datetime: Whether datetime is included
        has_tools: Whether tools are included
        has_custom: Whether custom instructions are included

    Returns:
        Float between 0.0 (completely static) and 1.0 (highly dynamic)
    """
    score = 0.0

    # Base score for different types of dynamic content
    if has_datetime:
        score += 0.2  # Datetime changes frequently
    if has_tools:
        score += 0.3  # Tools can change but less frequently
    if has_custom:
        score += 0.1  # Custom content is user-controlled

    # Add score for generator-based dynamic blocks
    generator_blocks = [
        section
        for section in dynamic_sections.values()
        if section.get("type") == "generator_block"
    ]
    score += len(generator_blocks) * 0.15

    # Cap at 1.0
    return min(score, 1.0)


def validate_prompt_configuration(
    agent_name: str, blocks_config: dict[str, Any]
) -> dict[str, Any]:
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
    from .builder.registry import list_all_agents

    if agent_name not in list_all_agents():
        warnings.append(
            f"Agent '{agent_name}' not in registry, using default configuration"
        )

    # Check block dependencies (simplified validation)
    selected_blocks = blocks_config.get("selected_blocks", [])
    if not selected_blocks:
        errors.append("No blocks selected")

    # Check for required core blocks
    core_blocks = ["role", "communication"]
    missing_core = [block for block in core_blocks if block not in selected_blocks]
    if missing_core:
        warnings.append(f"Missing recommended core blocks: {missing_core}")

    return {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}


def export_prompt_configuration(
    agent_name: str, builder_config: dict[str, Any]
) -> dict[str, Any]:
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
        },
    }


def import_prompt_configuration(config_data: dict[str, Any]) -> dict[str, Any]:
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
            "version": version,
        }

    except Exception as e:
        return {"success": False, "error": f"Failed to import configuration: {str(e)}"}


def get_block_details(
    block_id: str, agent_name: str = "default"
) -> dict[str, Any] | None:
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

    # Normalize enum fields to plain strings for frontend compatibility
    category_str = (
        getattr(block.category, "value", str(block.category))
        if block.category is not None
        else None
    )
    type_str = (
        getattr(block.block_type, "value", str(block.block_type))
        if block.block_type is not None
        else None
    )

    # Ensure content is a string (never None) to avoid frontend loaders stalling
    content_str = (
        rendered_content if isinstance(rendered_content, str) else (block.content or "")
    )

    return {
        "id": block.id,
        "name": block.name,
        "category": category_str,
        "type": type_str,
        "description": block.description,
        "content": content_str,
        "tags": block.tags,
        "priority": block.priority,
        "enabled": block.enabled,
        "dependencies": block.dependencies,
    }
