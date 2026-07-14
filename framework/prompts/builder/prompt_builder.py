"""
Prompt builder for assembling system prompts from blocks.

Reads all block metadata and content from the global PromptBlockRegistry
(single source of truth). The builder handles ordering, XML wrapping,
and token estimation.

Usage:
    from framework.prompts import build_prompt
    from framework.models.enums import ExecutionType

    result = build_prompt(agent_name="MainAgent", role=ExecutionType.AGENT)
    print(result.prompt)
"""

import asyncio
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import litellm

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.logging.enhanced_logger import get_logger
from framework.prompts.agent_blocks import (
    get_agent_blocks,
    get_agent_static_content_overrides,
    list_agents,
)
from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry
from framework.prompts.builder.prompt import Prompt
from framework.prompts.configuration import (
    CUSTOM_INSTRUCTIONS_BLOCK_ID,
    LEGACY_CUSTOM_INSTRUCTIONS_ORIGIN_KEY,
    LEGACY_SYSTEM_PROMPT_ORIGIN_KEY,
    block_ids_with_custom_instructions,
    validate_prompt_block_ids,
)
from framework.prompts.metadata_overrides import (
    PROMPT_BLOCK_METADATA_OVERRIDE_FIELDS,
    prompt_block_registrations_with_overrides,
    validate_prompt_block_overrides,
)
from framework.prompts.models import PromptBlock, PromptResult
from framework.prompts.runtime_blocks import get_configurable_dynamic_block_ids, get_default_dynamic_block_ids

logger = get_logger()


def build_prompt(
    blocks: list[str] | None = None,
    agent_name: str = "default",
    custom_instructions: str | None = None,
    block_overrides: dict[str, dict[str, Any]] | None = None,
    token_count_model: str | None = None,
    *,
    role: Any = None,
) -> PromptResult:
    """Build a system prompt from blocks.

    Args:
        blocks: List of block IDs to include. If None, uses agent defaults.
        agent_name: Agent name for getting default blocks.
        custom_instructions: Custom instructions to append.
        block_overrides: Override content for specific blocks.

    Returns:
        PromptResult with assembled prompt and metadata.
    """
    builder = PromptBuilder(agent_name, role=role)
    if blocks is not None:
        builder.set_enabled_blocks(
            block_ids_with_custom_instructions(blocks, custom_instructions),
            load_missing_known_blocks=True,
        )
    builder.set_custom_instructions(custom_instructions)

    if block_overrides:
        builder.set_block_contents(
            {
                block_id: override.get("content")
                for block_id, override in block_overrides.items()
                if isinstance(override, dict) and "content" in override
            }
        )

    return builder.build(token_count_model=token_count_model)


def _estimate_tokens(text: str, *, model: str | None = None) -> int | None:
    """Estimate token count for text. Returns None if estimation fails."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return None
    try:
        return litellm.token_counter(model=model or DEFAULT_AGENT_LLM_MODEL, text=text)
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(f"Token estimation failed: {e}")
        return None


def _reg_to_prompt_block(reg: PromptBlockRegistration) -> PromptBlock:
    """Convert a registry registration to a PromptBlock model."""
    is_dynamic = reg.builder is not None
    return PromptBlock(
        id=reg.name,
        name=reg.name.replace("_", " ").title(),
        description=reg.description or f"{reg.name.replace('_', ' ').title()} prompt block",
        category=reg.category,
        content=reg.content or "",
        body=reg.content or "",
        block_type="dynamic" if is_dynamic else "static",
        message=reg.message or "system",
        mode=reg.mode or "cached",
        scope=reg.scope or "conversation",
        tags=list(reg.tags),
        order=reg.order,
        ttl=reg.ttl,
        agents=list(reg.agents),
        roles=list(reg.roles),
        enabled=reg.enabled,
    )


def _custom_instructions_prompt_block() -> PromptBlock:
    return PromptBlock(
        id=CUSTOM_INSTRUCTIONS_BLOCK_ID,
        name="Custom Instructions",
        description="Plain-language instructions added for this agent.",
        category="core",
        content="",
        body="",
        block_type="static",
        message="system",
        mode="cached",
        scope="conversation",
        tags=[],
        order=9_900,
        enabled=True,
    )


def _apply_prompt_block_override(
    block: PromptBlock,
    override: Mapping[str, Any] | None,
) -> PromptBlock:
    if not isinstance(override, Mapping):
        return block
    updates = {field: override[field] for field in PROMPT_BLOCK_METADATA_OVERRIDE_FIELDS if field in override}
    if block.block_type == "static" and isinstance(override.get("content"), str):
        updates["content"] = override["content"]
        updates["body"] = override["content"]
    return block.model_copy(update=updates) if updates else block


def _prompt_block_sort_key(block: PromptBlock) -> tuple[int, str]:
    order = block.order
    if not isinstance(order, int) or isinstance(order, bool):
        order = 10_000
    return order, block.id


def list_available_blocks(
    agent_name: str | None = None,
    *,
    role: Any = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[PromptBlock]:
    """List all available configurable blocks with metadata."""
    overrides = validate_prompt_block_overrides(prompt_block_overrides)
    blocks: list[PromptBlock] = []
    registrations = prompt_block_registrations_with_overrides(
        agent_name=agent_name,
        role=role,
        registrations=prompt_block_registry.list(
            None if overrides else agent_name,
            role=None if overrides else role,
            renderable_only=True,
        ),
        overrides=overrides,
    )
    for reg, override in registrations:
        if not reg.configurable:
            continue
        blocks.append(_apply_prompt_block_override(_reg_to_prompt_block(reg), override))
    blocks.append(_custom_instructions_prompt_block())
    return sorted(blocks, key=_prompt_block_sort_key)


# =============================================================================
# API FUNCTIONS (for frontend/endpoint consumption)
# =============================================================================


def list_prompt_blocks(
    agent_name: str | None = None,
    *,
    role: Any = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[PromptBlock]:
    """List all available prompt blocks with metadata."""
    return list_available_blocks(agent_name, role=role, prompt_block_overrides=prompt_block_overrides)


def get_agent_defaults(agent_name: str, *, role: Any = None) -> dict[str, Any]:
    """Get default configuration for an agent."""
    return {
        "agent_name": agent_name,
        "block_ids": [
            *get_agent_blocks(agent_name, role=role),
            *get_default_dynamic_block_ids(agent_name),
        ],
        "available_agents": list_agents(),
    }


def build_prompt_preview(
    agent_name: str,
    static_block_ids: list[str],
    custom_instructions: str | None = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    role: Any = None,
) -> dict[str, Any]:
    """Build a prompt preview for the frontend."""
    overrides = validate_prompt_block_overrides(prompt_block_overrides)
    validation = validate_prompt_configuration(
        agent_name,
        {
            "block_ids": static_block_ids,
            "prompt_block_overrides": overrides,
            "role": role,
        },
    )
    if not validation["valid"]:
        raise ValueError(f"Invalid prompt preview configuration: {validation['errors']}")

    builder = PromptBuilder(agent_name, role=role)
    selected_static_block_ids = block_ids_with_custom_instructions(static_block_ids, custom_instructions)
    builder.add_db_static_blocks(overrides)
    builder.set_enabled_blocks(selected_static_block_ids, load_missing_known_blocks=bool(overrides))
    if overrides:
        builder.set_block_contents(
            get_agent_static_content_overrides(agent_name, role=role, prompt_block_overrides=overrides)
        )

    if custom_instructions:
        builder.set_custom_instructions(custom_instructions)

    result = builder.build()

    dynamic_sections = {}
    static_sections = {}
    for bid in result.blocks_used:
        reg = prompt_block_registry.get_block(bid)
        if reg and reg.builder:
            dynamic_sections[bid] = {"type": "dynamic"}
        else:
            static_sections[bid] = {"type": "static"}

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

    try:
        block_ids = validate_prompt_block_ids(blocks_config.get("block_ids", []), field_name="block_ids")
    except ValueError as exc:
        errors.append(str(exc))
        return {"valid": False, "errors": errors, "warnings": warnings}
    prompt_block_overrides = blocks_config.get("prompt_block_overrides")
    effective_prompt_block_overrides = prompt_block_overrides if isinstance(prompt_block_overrides, dict) else None
    role = blocks_config.get("role")
    allowed_block_ids = {
        block.id
        for block in list_available_blocks(
            agent_name,
            role=role,
            prompt_block_overrides=effective_prompt_block_overrides,
        )
        if block.enabled
    }
    allowed_block_ids.add(CUSTOM_INSTRUCTIONS_BLOCK_ID)
    allowed_block_ids.update(
        block_id
        for block_id in get_configurable_dynamic_block_ids(
            agent_name,
            prompt_block_overrides=effective_prompt_block_overrides,
        )
        if not isinstance(effective_prompt_block_overrides, Mapping)
        or not isinstance(effective_prompt_block_overrides.get(block_id), Mapping)
        or effective_prompt_block_overrides[block_id].get("enabled", True) is True
    )

    if effective_prompt_block_overrides:
        allowed_block_ids.update(
            block_id
            for block_id, override in effective_prompt_block_overrides.items()
            if isinstance(override, Mapping) and override.get("enabled", True) is True
        )
    invalid_block_ids = [block_id for block_id in block_ids if block_id not in allowed_block_ids]
    if invalid_block_ids:
        errors.append(f"Unknown prompt blocks: {invalid_block_ids}")

    missing_core = [b for b in ["role", "communication"] if b not in block_ids]
    if missing_core:
        warnings.append(f"Missing recommended core blocks: {missing_core}")

    return {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}


def get_block_details(
    block_id: str,
    agent_name: str | None = None,
    *,
    role: Any = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Get detailed information about a specific block."""
    block_metadata = next(
        (
            block
            for block in list_available_blocks(
                agent_name,
                role=role,
                prompt_block_overrides=prompt_block_overrides,
            )
            if block.id == block_id
        ),
        None,
    )
    if block_metadata is None:
        return None

    details = block_metadata.model_dump()
    reg = prompt_block_registry.get_block(block_id)
    if block_metadata.block_type == "static":
        details["body"] = block_metadata.body
        details["content"] = block_metadata.content
    else:
        details["body"] = reg.body if reg and reg.body is not None else ""
        details["content"] = prompt_block_registry.render_block_sync(block_id) or ""
    details["is_dynamic"] = block_metadata.is_dynamic
    return details


class PromptBuilder:
    """
    Builder class for assembling system prompts with advanced configuration.

    Reads block metadata from the global PromptBlockRegistry.
    """

    def __init__(self, agent_name: str = "default", *, role: Any = None):
        self.agent_name = agent_name
        self.role = role
        self.blocks: dict[str, PromptBlock] = {}
        self.custom_instructions: str | None = None
        self._include_custom_instructions = True
        self._ordered_block_ids: list[str] = []
        self._load_default_blocks()

    def _load_default_blocks(self) -> None:
        """Load default blocks for the agent from registry.

        ``self.blocks`` insertion order IS the prompt render order and
        feeds the provider prompt cache, so we sort canonically here
        rather than trust ``get_agent_blocks`` to keep doing it. A
        future regression in that helper would otherwise surface as
        mysterious cache-miss cost/latency spikes with no obvious link.
        """
        for block_id in get_agent_blocks(self.agent_name, role=self.role):
            reg = prompt_block_registry.get_block(block_id)
            if reg is not None:
                self.blocks[block_id] = _reg_to_prompt_block(reg)
        self.blocks = dict(sorted(self.blocks.items(), key=self._canonical_sort_key))
        self._ordered_block_ids = list(self.blocks)

    def set_custom_instructions(self, instructions: str | None) -> "PromptBuilder":
        self.custom_instructions = instructions
        return self

    def set_block_content(self, block_id: str, content: str | None) -> "PromptBuilder":
        block = self.blocks.get(block_id)
        if block is None or content is None:
            return self
        block.content = content
        block.body = content
        block.block_type = "static"
        return self

    def set_block_contents(self, overrides: Mapping[str, str | None]) -> "PromptBuilder":
        for block_id, content in overrides.items():
            self.set_block_content(block_id, content)
        return self

    def add_db_static_blocks(self, overrides: Mapping[str, Mapping[str, Any]]) -> "PromptBuilder":
        """Load selected DB-only static blocks before applying composition order."""
        for block_id, override in overrides.items():
            if block_id in self.blocks or override.get("type") != "static":
                continue
            content = override.get("content")
            if not isinstance(content, str):
                continue
            self.blocks[block_id] = PromptBlock(
                id=block_id,
                name=block_id.replace("_", " ").replace("-", " ").title(),
                description=str(override.get("description", "")),
                category="custom",
                content=content,
                body=content,
                block_type="static",
                message=str(override.get("message", "system")),
                mode=str(override.get("mode", "cached")),
                scope=str(override.get("scope", "conversation")),
                tags=list(override.get("tags", [])),
                order=override.get("order"),
                ttl=override.get("ttl"),
                enabled=bool(override.get("enabled", True)),
                origin_key=override.get("origin_key"),
            )
        return self

    def set_enabled_blocks(
        self,
        enabled_block_ids: list[str],
        *,
        load_missing_known_blocks: bool = False,
    ) -> "PromptBuilder":
        """Mark the listed static prompt blocks enabled and the rest disabled.

        The input list is the authoritative order for selected static blocks.
        Callers partition the unified composition by lane while preserving
        relative order within each lane.
        """
        if load_missing_known_blocks:
            self._ensure_known_blocks(enabled_block_ids)
        allowed_block_ids = set(self.blocks) | {CUSTOM_INSTRUCTIONS_BLOCK_ID}
        requested = validate_prompt_block_ids(enabled_block_ids, field_name="block_ids")
        ignored = [block_id for block_id in requested if block_id not in allowed_block_ids]
        if ignored:
            raise ValueError(f"Unknown static prompt block ids for agent {self.agent_name!r}: {ignored}")
        selected = {block_id for block_id in requested if block_id in allowed_block_ids}
        self._include_custom_instructions = CUSTOM_INSTRUCTIONS_BLOCK_ID in selected
        for block_id, block in self.blocks.items():
            block.enabled = block_id in selected
        self.blocks = {
            block_id: self.blocks[block_id]
            for block_id in requested
            if block_id != CUSTOM_INSTRUCTIONS_BLOCK_ID and block_id in self.blocks
        }
        self._ordered_block_ids = requested
        return self

    def _ensure_known_blocks(self, enabled_block_ids: list[str]) -> None:
        """Load any requested static blocks that aren't in the agent's defaults.

        Newly loaded blocks are re-sorted into canonical position so
        ``self.blocks`` iteration order tracks registry ``order`` regardless
        of the order they appeared in ``enabled_block_ids``.
        """
        added = False
        for block_id in validate_prompt_block_ids(enabled_block_ids, field_name="block_ids"):
            if block_id in self.blocks:
                continue
            reg = prompt_block_registry.get_block(block_id)
            if reg is not None:
                self.blocks[block_id] = _reg_to_prompt_block(reg)
                added = True
        if added:
            self.blocks = dict(sorted(self.blocks.items(), key=self._canonical_sort_key))

    @staticmethod
    def _canonical_sort_key(item: tuple[str, PromptBlock]) -> tuple[int, str]:
        block_id, _block = item
        reg = prompt_block_registry.get_block(block_id)
        if reg is None:
            return (10_000, block_id)
        # Matches the tiebreaker in ``framework.prompts.agent_blocks``:
        # blocks without an explicit order sort after framework-provided
        # ones, then alphabetically by name.
        order = reg.order if reg.order is not None else 10_000
        return (order, block_id)

    def build(
        self,
        token_count_model: str | None = None,
    ) -> PromptResult:
        """Build the final prompt."""
        prompt = Prompt()
        blocks_used: list[str] = []

        for block_id in self._ordered_block_ids:
            if block_id == CUSTOM_INSTRUCTIONS_BLOCK_ID:
                if self.custom_instructions and self._include_custom_instructions:
                    prompt.add_block(CUSTOM_INSTRUCTIONS_BLOCK_ID, self.custom_instructions)
                    blocks_used.append(CUSTOM_INSTRUCTIONS_BLOCK_ID)
                continue
            block = self.blocks.get(block_id)
            if block is None or not block.enabled:
                continue
            content = self._render_block_content(block)
            if content:
                # Legacy imports are real blocks but keep the exact byte
                # contract of the legacy fields they replace: system_prompt
                # was raw text, custom instructions used the
                # <custom_instructions> wrapper regardless of block name.
                if block.origin_key == LEGACY_SYSTEM_PROMPT_ORIGIN_KEY:
                    prompt.add(content)
                elif block.origin_key == LEGACY_CUSTOM_INSTRUCTIONS_ORIGIN_KEY:
                    prompt.add_block(CUSTOM_INSTRUCTIONS_BLOCK_ID, content)
                else:
                    prompt.add_block(block.id, content)
                blocks_used.append(block.id)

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

    def _render_block_content(self, block: PromptBlock) -> str:
        """Render a single block's content.

        Async-builder (@prompt_block) blocks cannot render in this sync
        path; they get built per-request via ``build_blocks`` and merged
        separately. For them, ``render_block_sync`` returns ``""``.
        """
        if block.block_type == "static" and block.content:
            return block.content
        return prompt_block_registry.render_block_sync(block.id)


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
