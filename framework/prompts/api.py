"""
API functions for frontend interaction with the prompt system.
"""

from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.prompts.blocks import BLOCKS, DYNAMIC_BLOCKS
from framework.prompts.builder import PromptBuilder, list_available_blocks
from framework.prompts.models import BlockInfo
from framework.prompts.registry import get_agent_blocks, list_agents

logger = get_logger()


def list_prompt_blocks(agent_name: str | None = None) -> list[BlockInfo]:
    """List all available prompt blocks with metadata."""
    return list_available_blocks(agent_name or "default")


def get_agent_defaults(agent_name: str) -> dict[str, Any]:
    """Get default configuration for an agent."""
    blocks = get_agent_blocks(agent_name)
    return {
        "agent_name": agent_name,
        "all_blocks": blocks,
        "available_agents": list_agents(),
    }


def build_prompt_preview(
    agent_name: str,
    selected_blocks: list[str],
    include_datetime: bool = True,
    custom_instructions: str | None = None,
    block_overrides: dict[str, dict[str, Any]] | None = None,
    custom_blocks: list[dict[str, Any]] | None = None,
    block_order: list[str] | None = None,
    agent_instance: Any | None = None,
) -> dict[str, Any]:
    """Build a prompt preview for the frontend."""
    builder = PromptBuilder(agent_name)
    
    for block_id in builder.blocks:
        builder.blocks[block_id].enabled = block_id in selected_blocks
    
    builder.set_datetime(include_datetime)
    
    if block_overrides:
        builder.set_block_overrides(block_overrides)
    if custom_blocks:
        builder.set_custom_blocks(custom_blocks)
    if block_order:
        builder.set_block_order(block_order)
    if custom_instructions:
        builder.set_custom_instructions(custom_instructions)
    
    result = builder.build()
    
    dynamic_sections = {bid: {"type": "dynamic"} for bid in result.blocks_used if bid in DYNAMIC_BLOCKS}
    static_sections = {bid: {"type": "static"} for bid in result.blocks_used if bid in BLOCKS}
    
    return {
        "preview": result.prompt,
        "full_prompt": result.prompt,
        "blocks_used": result.blocks_used,
        "estimated_tokens": result.token_count,
        "metadata": result.metadata,
        "dynamic_analysis": {
            "dynamic_sections": dynamic_sections,
            "static_sections": static_sections,
            "summary": {
                "total_dynamic_sections": len(dynamic_sections),
                "total_static_sections": len(static_sections),
            },
        },
    }


def validate_prompt_configuration(agent_name: str, blocks_config: dict[str, Any]) -> dict[str, Any]:
    """Validate a prompt configuration."""
    errors = []
    warnings = []
    
    if agent_name not in list_agents() and agent_name != "default":
        warnings.append(f"Agent '{agent_name}' not in registry")
    
    selected_blocks = blocks_config.get("selected_blocks", [])
    if not selected_blocks:
        errors.append("No blocks selected")
    
    missing_core = [b for b in ["role", "communication"] if b not in selected_blocks]
    if missing_core:
        warnings.append(f"Missing recommended core blocks: {missing_core}")
    
    return {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}


def get_block_details(block_id: str, agent_name: str = "default") -> dict[str, Any] | None:
    """Get detailed information about a specific block."""
    if block_id not in BLOCKS and block_id not in DYNAMIC_BLOCKS:
        return None
    
    if block_id in BLOCKS:
        content = BLOCKS[block_id]
        is_dynamic = False
        generator = None
    else:
        gen_fn = DYNAMIC_BLOCKS[block_id]
        try:
            import inspect
            sig = inspect.signature(gen_fn)
            content = gen_fn({}) if len(sig.parameters) > 0 else gen_fn()
        except Exception:
            content = ""
        is_dynamic = True
        generator = gen_fn.__name__
    
    core = {"role", "background", "communication", "instructions", "answer_format"}
    context = {"datetime", "salesforce_mappings", "salesforce_user_summary"}
    category = "core" if block_id in core else ("context" if block_id in context else "capabilities")
    
    return {
        "id": block_id,
        "name": block_id.replace("_", " ").title(),
        "category": category,
        "type": "dynamic" if is_dynamic else "static",
        "content": content or "",
        "is_dynamic": is_dynamic,
        "generator_function": generator,
    }


__all__ = [
    "list_prompt_blocks",
    "get_agent_defaults",
    "build_prompt_preview",
    "validate_prompt_configuration",
    "get_block_details",
]
