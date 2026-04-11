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
from framework.prompts.configuration import normalize_prompt_block_ids
from framework.prompts.models import PromptBlock, PromptResult
from framework.prompts.registry import get_agent_blocks, list_agents

logger = get_logger()


def build_prompt(
    blocks: list[str] | None = None,
    agent_name: str = "default",
    context: dict[str, Any] | None = None,
    custom_instructions: str | None = None,
    include_datetime: bool = False,
    block_overrides: dict[str, dict[str, Any]] | None = None,
    token_count_model: str | None = None,
) -> PromptResult:
    """Build a system prompt from blocks.

    Args:
        blocks: List of block IDs to include. If None, uses agent defaults.
        agent_name: Agent name for getting default blocks.
        context: Context data for dynamic blocks.
        custom_instructions: Custom instructions to append.
        include_datetime: Whether to include datetime block in the static prompt.
            Defaults to False -- datetime is tier-3 (turn ephemeral) and should
            be injected per-turn as a system reminder, not baked into the cached
            system prompt.
        block_overrides: Override content for specific blocks.

    Returns:
        PromptResult with assembled prompt and metadata.
    """
    builder = PromptBuilder(agent_name)
    if blocks is not None:
        builder.set_enabled_blocks(blocks, allow_missing_known_blocks=True)
    builder.set_datetime(include_datetime)
    builder.set_custom_instructions(custom_instructions)

    if block_overrides:
        builder.set_block_contents(
            {
                block_id: override.get("content")
                for block_id, override in block_overrides.items()
                if isinstance(override, dict) and "content" in override
            }
        )

    return builder.build(
        additional_context=context,
        token_count_model=token_count_model,
    )


def _render_block(block_id: str, context: dict[str, Any]) -> str:
    """Render a single block's content."""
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
    blocks = list(get_agent_blocks(agent_name))
    return {
        "agent_name": agent_name,
        "all_blocks": blocks,
        "available_agents": list_agents(),
    }


def build_prompt_preview(
    agent_name: str,
    block_ids: list[str],
    custom_instructions: str | None = None,
) -> dict[str, Any]:
    """Build a prompt preview for the frontend."""
    builder = PromptBuilder(agent_name)
    builder.set_enabled_blocks(block_ids)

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

    block_ids = normalize_prompt_block_ids(blocks_config.get("block_ids", []))
    if not block_ids:
        errors.append("No blocks selected")

    missing_core = [b for b in ["role", "communication"] if b not in block_ids]
    if missing_core:
        warnings.append(f"Missing recommended core blocks: {missing_core}")

    return {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}


def get_block_details(block_id: str, _agent_name: str = "default") -> dict[str, Any] | None:
    """Get detailed information about a specific block."""
    block_metadata = next((block for block in list_available_blocks(_agent_name) if block.id == block_id), None)
    if block_metadata is None:
        return None

    details = block_metadata.model_dump()
    details["content"] = _render_block(block_id, {"agent_name": _agent_name}) or ""
    details["type"] = details["block_type"]
    details["is_dynamic"] = block_metadata.is_dynamic
    details["generator_function"] = details.get("generator_function") or details.get("generator")
    return details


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
        self.include_datetime = False
        self.custom_instructions: str | None = None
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

    def set_custom_instructions(self, instructions: str | None) -> "PromptBuilder":
        self.custom_instructions = instructions
        return self

    def set_block_content(self, block_id: str, content: str | None) -> "PromptBuilder":
        block = self.blocks.get(block_id)
        if block is None or content is None:
            return self
        block.content = content
        block.block_type = "static"
        block.generator = None
        block.generator_function = None
        return self

    def set_block_contents(self, overrides: dict[str, str | None]) -> "PromptBuilder":
        for block_id, content in overrides.items():
            self.set_block_content(block_id, content)
        return self

    def set_enabled_blocks(
        self,
        block_ids: list[str],
        *,
        allow_missing_known_blocks: bool = False,
    ) -> "PromptBuilder":
        if allow_missing_known_blocks:
            self._ensure_known_blocks(block_ids)
        ordered_block_ids = normalize_prompt_block_ids(block_ids, allowed_block_ids=set(self.blocks))
        ordered_blocks: dict[str, PromptBlock] = {block_id: self.blocks[block_id] for block_id in ordered_block_ids}
        for block_id, block in self.blocks.items():
            if block_id not in ordered_blocks:
                ordered_blocks[block_id] = block

        selected_block_ids = set(ordered_block_ids)
        self.blocks = ordered_blocks
        for block_id, block in self.blocks.items():
            block.enabled = block_id in selected_block_ids
        return self

    def _ensure_known_blocks(self, block_ids: list[str]) -> None:
        for block_id in normalize_prompt_block_ids(block_ids):
            if block_id in self.blocks:
                continue
            if block_id in BLOCKS:
                self.blocks[block_id] = PromptBlock(
                    id=block_id,
                    name=block_id.replace("_", " ").title(),
                    category=get_block_category(block_id),
                    block_type="static",
                    content=BLOCKS[block_id],
                )
                continue
            if block_id in DYNAMIC_BLOCKS:
                self.blocks[block_id] = PromptBlock(
                    id=block_id,
                    name=block_id.replace("_", " ").title(),
                    category=get_block_category(block_id),
                    block_type="dynamic",
                    generator=DYNAMIC_BLOCKS[block_id].__name__,
                )
                continue
            if block_id.startswith("artifact_"):
                from framework.artifacts.artifact import ARTIFACTS

                spec = ARTIFACTS.get(block_id.removeprefix("artifact_"))
                if spec:
                    self.blocks[block_id] = PromptBlock(
                        id=block_id,
                        name=spec.label,
                        description=f"{spec.label} artifact prompt block",
                        category=get_block_category(block_id),
                        block_type="static",
                        content=spec.prompt or spec.default_prompt,
                    )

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
                "total_blocks": len(blocks_used),
                "build_timestamp": datetime.now().isoformat(),
            },
        )

    def _render_block_content(self, block: PromptBlock, context: dict[str, Any]) -> str:
        """Render a single block's content."""
        if block.block_type == "static" and block.content:
            return block.content
        return _render_block(block.id, context)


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
