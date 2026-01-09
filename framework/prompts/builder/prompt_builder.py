"""
Prompt builder for assembling system prompts from blocks.

Usage:
    from framework.prompts import build_prompt
    
    result = build_prompt(agent_name="MainAgent")
    print(result.prompt)

Note: Tool definitions are passed via the API's 'tools' parameter, not in the system prompt.
This follows industry best practices and saves significant tokens.
"""

import inspect
from datetime import datetime
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.prompts.blocks import BLOCKS, DYNAMIC_BLOCKS
from framework.prompts.builder.prompt import Prompt
from framework.prompts.models import BlockInfo, PromptBlock, PromptResult
from framework.prompts.registry import get_agent_blocks

import litellm
from config.settings import DEFAULT_AGENT_LLM_MODEL

logger = get_logger()


def build_prompt(
    blocks: list[str] | None = None,
    agent_name: str = "default",
    context: dict[str, Any] | None = None,
    custom_instructions: str | None = None,
    include_datetime: bool = True,
    block_overrides: dict[str, dict[str, Any]] | None = None,
    token_count_model: str | None = None,
) -> PromptResult:
    """
    Build a system prompt from blocks.
    
    Args:
        blocks: List of block IDs to include. If None, uses agent defaults.
        agent_name: Agent name for getting default blocks.
        context: Context data for dynamic blocks.
        custom_instructions: Custom instructions to append.
        include_datetime: Whether to include datetime block.
        block_overrides: Override content for specific blocks.
    
    Returns:
        PromptResult with assembled prompt and metadata.
    """
    if blocks is None:
        blocks = get_agent_blocks(agent_name)
    
    if include_datetime and "datetime" not in blocks:
        blocks = blocks + ["datetime"]
    
    context = context or {}
    block_overrides = block_overrides or {}
    
    prompt = Prompt()
    blocks_used: list[str] = []
    
    for block_id in blocks:
        content = _render_block(block_id, context, block_overrides.get(block_id))
        if content:
            prompt.add_block(block_id, content)
            blocks_used.append(block_id)
    
    if custom_instructions:
        prompt.add_block("custom_instructions", custom_instructions)
        blocks_used.append("custom_instructions")
    
    prompt_text = prompt.render()
    token_count = _estimate_tokens(prompt_text, model=token_count_model)
    
    return PromptResult(
        prompt=prompt_text,
        blocks_used=blocks_used,
        token_count=token_count,
        metadata={
            "agent_name": agent_name,
            "total_blocks": len(blocks_used),
            "build_timestamp": datetime.now().isoformat(),
        },
    )


def _render_block(block_id: str, context: dict[str, Any], override: dict[str, Any] | None = None) -> str:
    """Render a single block's content."""
    if override and "content" in override:
        return override["content"] or ""
    
    if block_id in BLOCKS:
        return BLOCKS[block_id]
    
    if block_id in DYNAMIC_BLOCKS:
        generator = DYNAMIC_BLOCKS[block_id]
        try:
            sig = inspect.signature(generator)
            if len(sig.parameters) > 0:
                return generator(context)
            return generator()
        except Exception as e:
            logger.warning(f"Failed to render dynamic block '{block_id}': {e}")
            return ""
    
    # Block not found - log for debugging
    logger.debug(f"Block '{block_id}' not found in BLOCKS or DYNAMIC_BLOCKS")
    return ""


def _estimate_tokens(text: str, *, model: str | None = None) -> int | None:
    """Estimate token count for text. Returns None if estimation fails."""
    try:
        return litellm.token_counter(model=model or DEFAULT_AGENT_LLM_MODEL, text=text)
    except Exception as e:
        logger.warning(f"Token estimation failed: {e}")
        return None


def _get_block_category(block_id: str) -> str:
    """Get category for a block ID."""
    core = {"role", "background", "communication", "instructions", "answer_format"}
    context = {"datetime", "salesforce_mappings", "salesforce_user_summary"}
    return "core" if block_id in core else ("context" if block_id in context else "capabilities")


def list_available_blocks(agent_name: str = "default") -> list[BlockInfo]:
    """List all available blocks with metadata."""
    result = []
    
    for block_id, content in BLOCKS.items():
        result.append(BlockInfo(
            id=block_id,
            name=block_id.replace("_", " ").title(),
            description=f"{block_id.replace('_', ' ').title()} prompt block",
            category=_get_block_category(block_id),
            content=content,
            is_dynamic=False,
            block_type="static",
        ))
    
    for block_id, generator in DYNAMIC_BLOCKS.items():
        result.append(BlockInfo(
            id=block_id,
            name=block_id.replace("_", " ").title(),
            description=f"Dynamic {block_id.replace('_', ' ')} context",
            category="context",
            content="",
            is_dynamic=True,
            block_type="dynamic",
            generator_function=generator.__name__,
        ))
    
    return result


class PromptBuilder:
    """Builder class for assembling system prompts."""

    def __init__(self, agent_name: str = "default"):
        self.agent_name = agent_name
        self.blocks: dict[str, PromptBlock] = {}
        self.context_data: dict[str, Any] = {}
        self.include_datetime = True
        self.custom_instructions: str | None = None
        self.block_overrides: dict[str, dict[str, Any]] = {}
        self.custom_blocks: list[dict[str, Any]] = []
        self.block_order: list[str] | None = None
        self._block_generators = dict(DYNAMIC_BLOCKS)
        self._load_default_blocks()

    def _load_default_blocks(self) -> None:
        """Load default blocks for the agent."""
        for block_id in get_agent_blocks(self.agent_name):
            if block_id in BLOCKS:
                self.blocks[block_id] = PromptBlock(
                    id=block_id,
                    name=block_id.replace("_", " ").title(),
                    category=_get_block_category(block_id),
                    block_type="static",
                    content=BLOCKS[block_id],
                )
            elif block_id in DYNAMIC_BLOCKS:
                self.blocks[block_id] = PromptBlock(
                    id=block_id,
                    name=block_id.replace("_", " ").title(),
                    category="context",
                    block_type="dynamic",
                    generator=DYNAMIC_BLOCKS[block_id].__name__,
                )

    def add_block(self, block_id: str, name: str, category: Any, content: str | None = None,
                  generator: str | None = None, description: str | None = None,
                  tags: list[str] | None = None, priority: int = 0) -> "PromptBuilder":
        """Add a block to the builder."""
        cat_str = category.value if hasattr(category, "value") else str(category)
        self.blocks[block_id] = PromptBlock(
            id=block_id,
            name=name,
            category=cat_str,
            block_type="dynamic" if generator else "static",
            content=content,
            generator=generator,
            description=description,
            tags=tags or [],
            priority=priority,
        )
        return self

    def remove_block(self, block_id: str) -> "PromptBuilder":
        """Remove a block from the builder."""
        self.blocks.pop(block_id, None)
        return self

    def add_context(self, name: str, context: Any) -> "PromptBuilder":
        """Add context data."""
        self.context_data[name] = context
        return self

    def set_datetime(self, include: bool) -> "PromptBuilder":
        self.include_datetime = include
        return self

    def set_block_overrides(self, overrides: dict[str, dict[str, Any]]) -> "PromptBuilder":
        self.block_overrides = overrides or {}
        return self

    def set_custom_blocks(self, custom_blocks: list[dict[str, Any]]) -> "PromptBuilder":
        self.custom_blocks = custom_blocks or []
        return self

    def set_block_order(self, block_order: list[str]) -> "PromptBuilder":
        self.block_order = block_order
        return self

    def set_custom_instructions(self, instructions: str | None) -> "PromptBuilder":
        self.custom_instructions = instructions
        return self

    def build(
        self,
        examples: list[dict[str, Any]] | None = None,
        additional_context: dict[str, Any] | None = None,
        tool_manager: Any | None = None,
        token_count_model: str | None = None,
        **_ignored_kwargs: Any,
    ) -> PromptResult:
        """Build the final prompt."""
        _ = tool_manager  # Backward-compatible parameter (intentionally unused)
        context = dict(self.context_data)
        if additional_context:
            context.update(additional_context)
        
        enabled_blocks = [b for b in self.blocks.values() if b.enabled]
        
        for cb_data in self.custom_blocks:
            enabled_blocks.append(PromptBlock(
                id=cb_data.get("id", f"custom_{len(enabled_blocks)}"),
                name=cb_data.get("name", "Custom Block"),
                category="core",
                block_type="static",
                content=cb_data.get("content", ""),
                priority=cb_data.get("priority", 0),
                enabled=True,
            ))
        
        enabled_blocks.sort(key=lambda b: -b.priority)
        
        if self.block_order:
            block_map = {b.id: b for b in enabled_blocks}
            ordered = [block_map[bid] for bid in self.block_order if bid in block_map]
            ordered.extend([b for b in enabled_blocks if b.id not in set(self.block_order)])
            enabled_blocks = ordered
        
        prompt = Prompt()
        blocks_used: list[str] = []
        
        for block in enabled_blocks:
            content = self._render_block(block, context)
            if content:
                prompt.add_block(block.id, content)
                blocks_used.append(block.id)

        if self.include_datetime and "datetime" not in blocks_used and "datetime" in DYNAMIC_BLOCKS:
            try:
                dt_content = DYNAMIC_BLOCKS["datetime"]()
                prompt.add_block("datetime", dt_content)
                blocks_used.append("datetime")
            except Exception:
                pass
        
        if examples:
            from framework.prompts.blocks import get_examples_context
            examples_content = get_examples_context(examples)
            if examples_content:
                prompt.add(examples_content)
                blocks_used.append("examples_context")
        
        if self.custom_instructions:
            prompt.add_block("custom_instructions", self.custom_instructions)
            blocks_used.append("custom_instructions")
        
        prompt_text = prompt.render()
        
        return PromptResult(
            prompt=prompt_text,
            blocks_used=blocks_used,
            token_count=_estimate_tokens(prompt_text, model=token_count_model),
            metadata={
                "agent_name": self.agent_name,
                "total_blocks": len(enabled_blocks),
                "build_timestamp": datetime.now().isoformat(),
            },
        )

    def _render_block(self, block: PromptBlock, context: dict[str, Any]) -> str:
        """Render a single block."""
        if block.id in self.block_overrides and "content" in self.block_overrides[block.id]:
            return self.block_overrides[block.id]["content"] or ""
        
        if block.block_type == "static":
            return block.content or ""
        
        if block.generator:
            gen_fn = self._block_generators.get(block.generator)
            if gen_fn:
                try:
                    sig = inspect.signature(gen_fn)
                    return gen_fn(context) if len(sig.parameters) > 0 else gen_fn()
                except Exception as e:
                    logger.warning(f"Failed to render block '{block.id}' with generator '{block.generator}': {e}")
        return ""

    def preview(self, max_length: int = 1000) -> str:
        return self.build().preview(max_length)

    def list_blocks(self) -> list[BlockInfo]:
        return list_available_blocks(self.agent_name)


__all__ = ["build_prompt", "list_available_blocks", "PromptBuilder"]
