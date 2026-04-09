"""
Prompt builder for assembling system prompts from blocks.

Usage:
    from framework.prompts import build_prompt

    result = build_prompt(agent_name="MainAgent")
    print(result.prompt)
"""

import inspect
from datetime import datetime
from typing import Any

import litellm

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.logging.enhanced_logger import get_logger
from framework.prompts.blocks import BLOCKS, DYNAMIC_BLOCKS, get_block_category
from framework.prompts.builder.prompt import Prompt
from framework.prompts.models import PromptBlock, PromptResult
from framework.prompts.registry import get_agent_blocks, list_agents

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

    context = dict(context) if context else {}
    context["agent_name"] = agent_name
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
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Failed to render dynamic block '{block_id}': {e}")
            return ""

    if block_id.startswith("artifact_"):
        from framework.artifacts.artifact import ARTIFACTS

        spec = ARTIFACTS.get(block_id.removeprefix("artifact_"))
        if spec:
            return spec.prompt or spec.default_prompt

    logger.debug(f"Block '{block_id}' not found in BLOCKS or DYNAMIC_BLOCKS")
    return ""


def _estimate_tokens(text: str, *, model: str | None = None) -> int | None:
    """Estimate token count for text. Returns None if estimation fails."""
    try:
        return litellm.token_counter(model=model or DEFAULT_AGENT_LLM_MODEL, text=text)
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(f"Token estimation failed: {e}")
        return None


def list_available_blocks(_agent_name: str = "default") -> list[PromptBlock]:
    """List all available blocks with metadata."""
    result: list[PromptBlock] = []

    for block_id, content in BLOCKS.items():
        result.append(
            PromptBlock(
                id=block_id,
                name=block_id.replace("_", " ").title(),
                description=f"{block_id.replace('_', ' ').title()} prompt block",
                category=get_block_category(block_id),
                content=content,
                block_type="static",
            )
        )

    for block_id, generator in DYNAMIC_BLOCKS.items():
        result.append(
            PromptBlock(
                id=block_id,
                name=block_id.replace("_", " ").title(),
                description=f"Dynamic {block_id.replace('_', ' ')} context",
                category="context",
                content="",
                block_type="dynamic",
                generator_function=generator.__name__,
            )
        )

    from framework.artifacts.artifact import ARTIFACTS

    seen = {b.id for b in result}
    for type_name, spec in ARTIFACTS.items():
        if not spec.agents:
            continue
        block_id = f"artifact_{type_name}"
        if block_id in seen:
            continue
        result.append(
            PromptBlock(
                id=block_id,
                name=spec.label,
                description=f"{spec.label} artifact prompt block",
                category=get_block_category(block_id),
                content=spec.prompt or spec.default_prompt,
                block_type="static",
            )
        )

    return result


# =============================================================================
# API FUNCTIONS (for frontend/endpoint consumption)
# =============================================================================


def list_prompt_blocks(agent_name: str | None = None) -> list[PromptBlock]:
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
    agent_instance: Any | None = None,  # noqa: ARG001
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
    errors: list[str] = []
    warnings: list[str] = []

    if agent_name not in list_agents() and agent_name != "default":
        warnings.append(f"Agent '{agent_name}' not in registry")

    selected_blocks = blocks_config.get("selected_blocks", [])
    if not selected_blocks:
        errors.append("No blocks selected")

    missing_core = [b for b in ["role", "communication"] if b not in selected_blocks]
    if missing_core:
        warnings.append(f"Missing recommended core blocks: {missing_core}")

    return {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}


def get_block_details(block_id: str, _agent_name: str = "default") -> dict[str, Any] | None:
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
            sig = inspect.signature(gen_fn)
            content = gen_fn({}) if len(sig.parameters) > 0 else gen_fn()
        except (ValueError, TypeError, RuntimeError):
            content = ""
        is_dynamic = True
        generator = gen_fn.__name__

    category = get_block_category(block_id)

    return {
        "id": block_id,
        "name": block_id.replace("_", " ").title(),
        "category": category,
        "type": "dynamic" if is_dynamic else "static",
        "content": content or "",
        "is_dynamic": is_dynamic,
        "generator_function": generator,
    }


class PromptBuilder:
    """
    Builder class for assembling system prompts with advanced configuration.

    Provides features beyond build_prompt():
    - Enable/disable individual blocks
    - Custom block ordering
    - Custom blocks injection
    - Block content overrides
    """

    def __init__(self, agent_name: str = "default"):
        self.agent_name = agent_name
        self.blocks: dict[str, PromptBlock] = {}
        self.context_data: dict[str, Any] = {}
        self.include_datetime = True
        self.custom_instructions: str | None = None
        self.block_overrides: dict[str, dict[str, Any]] = {}
        self.custom_blocks: list[dict[str, Any]] = []
        self.block_order: list[str] | None = None
        self._load_default_blocks()

    def _load_default_blocks(self) -> None:
        """Load default blocks for the agent."""
        for block_id in get_agent_blocks(self.agent_name):
            if block_id in BLOCKS:
                self.blocks[block_id] = PromptBlock(
                    id=block_id,
                    name=block_id.replace("_", " ").title(),
                    category=get_block_category(block_id),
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

    def add_block(
        self,
        block_id: str,
        name: str,
        category: Any,
        content: str | None = None,
        generator: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        priority: int = 0,
    ) -> "PromptBuilder":
        """Add a block to the builder."""
        cat_str = category.value if hasattr(category, "value") else str(category)
        content_str = content or ""
        description_str = description or ""
        self.blocks[block_id] = PromptBlock(
            id=block_id,
            name=name,
            category=cat_str,
            block_type="dynamic" if generator else "static",
            content=content_str,
            generator=generator,
            description=description_str,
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
        token_count_model: str | None = None,
    ) -> PromptResult:
        """Build the final prompt."""
        context = dict(self.context_data)
        if additional_context:
            context.update(additional_context)
        context["agent_name"] = self.agent_name

        enabled_blocks = [b for b in self.blocks.values() if b.enabled]

        for cb_data in self.custom_blocks:
            enabled_blocks.append(
                PromptBlock(
                    id=cb_data.get("id", f"custom_{len(enabled_blocks)}"),
                    name=cb_data.get("name", "Custom Block"),
                    category="core",
                    block_type="static",
                    content=cb_data.get("content", ""),
                    priority=cb_data.get("priority", 0),
                    enabled=True,
                )
            )

        enabled_blocks.sort(key=lambda b: -b.priority)

        if self.block_order:
            block_map = {b.id: b for b in enabled_blocks}
            ordered = [block_map[bid] for bid in self.block_order if bid in block_map]
            ordered.extend([b for b in enabled_blocks if b.id not in set(self.block_order)])
            enabled_blocks = ordered

        prompt = Prompt()
        blocks_used: list[str] = []

        for block in enabled_blocks:
            content = self._render_block_content(block, context)
            if content:
                prompt.add_block(block.id, content)
                blocks_used.append(block.id)

        if self.include_datetime and "datetime" not in blocks_used and "datetime" in DYNAMIC_BLOCKS:
            try:
                dt_content = DYNAMIC_BLOCKS["datetime"]()
                prompt.add_block("datetime", dt_content)
                blocks_used.append("datetime")
            except (ValueError, TypeError, RuntimeError):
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

    def _render_block_content(self, block: PromptBlock, context: dict[str, Any]) -> str:
        """Render a single block's content, checking overrides first."""
        # Check for content override
        override = self.block_overrides.get(block.id)
        if override and "content" in override:
            return override["content"] or ""

        # Delegate to shared render function
        return _render_block(block.id, context, override)

    def preview(self, max_length: int = 1000) -> str:
        return self.build().preview(max_length)

    def list_blocks(self) -> list[PromptBlock]:
        return list_available_blocks(self.agent_name)


__all__ = [
    "build_prompt",
    "list_available_blocks",
    "PromptBuilder",
    "list_prompt_blocks",
    "get_agent_defaults",
    "build_prompt_preview",
    "validate_prompt_configuration",
    "get_block_details",
]
