"""
Prompt builder for assembling the static system prompt from registered blocks.

Static block content comes from the global PromptBlockRegistry; tenant rows add
DB-only static blocks and content overrides. Dynamic blocks are rendered per
request by ``PromptBlockRegistry.build_blocks`` and never pass through here.

Usage:
    from framework.prompts import build_prompt
    from framework.models.enums import ExecutionType

    result = build_prompt(agent_name="MainAgent", role=ExecutionType.AGENT)
    print(result.prompt)
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from framework.prompts.agent_blocks import get_agent_blocks
from framework.prompts.block_registry import prompt_block_is_wrapped, prompt_block_registry
from framework.prompts.configuration import validate_prompt_block_ids
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.metadata_overrides import UNORDERED_PROMPT_BLOCK_ORDER

if TYPE_CHECKING:
    from framework.database.base import PromptBlockDefinition


@dataclass(frozen=True, slots=True)
class PromptResult:
    """The assembled prompt text and the ids of the blocks it contains, in render order."""

    prompt: str
    blocks_used: tuple[str, ...]


def build_prompt(
    blocks: list[str] | None = None,
    agent_name: str = "default",
    block_overrides: dict[str, dict[str, Any]] | None = None,
    *,
    role: Any = None,
) -> PromptResult:
    """Build a system prompt from static blocks.

    Args:
        blocks: Block IDs to include, in render order. ``None`` uses the agent's defaults.
        agent_name: Agent whose default blocks and targeting apply.
        block_overrides: ``{block_id: {"content": str}}`` content replacements for selected blocks.
    """
    builder = PromptBuilder(agent_name, role=role)
    if blocks is not None:
        builder.set_selected_blocks(blocks, load_missing_known_blocks=True)

    if block_overrides:
        builder.set_block_contents(
            {
                block_id: override.get("content")
                for block_id, override in block_overrides.items()
                if isinstance(override, dict) and "content" in override
            }
        )

    return builder.build()


def _canonical_block_sort_key(block_id: str) -> tuple[int, str]:
    """Sort by registry ``order`` (unordered blocks last), then by id, as ``get_agent_blocks`` does."""
    reg = prompt_block_registry.get_block(block_id)
    if reg is None or reg.order is None:
        return (UNORDERED_PROMPT_BLOCK_ORDER, block_id)
    return (reg.order, block_id)


class PromptBuilder:
    """Assemble one agent's static system prompt.

    ``self.blocks`` maps each available block id to its raw content. Its insertion
    order is the canonical render order until ``set_selected_blocks`` replaces it
    with the caller's explicit order. The rendered bytes feed the provider prompt
    cache, so the default order is derived from registry state, never from the
    order a helper happened to return.
    """

    def __init__(self, agent_name: str = "default", *, role: Any = None):
        self.agent_name = agent_name
        self.role = role
        self.blocks: dict[str, str] = {}
        for block_id in sorted(get_agent_blocks(agent_name, role=role), key=_canonical_block_sort_key):
            self._add_registered_static_block(block_id)

    def _add_registered_static_block(self, block_id: str) -> None:
        reg = prompt_block_registry.get_block(block_id)
        if reg is not None and reg.content is not None:
            self.blocks[block_id] = reg.content

    def set_block_content(self, block_id: str, content: str | None) -> "PromptBuilder":
        if block_id in self.blocks and content is not None:
            self.blocks[block_id] = content
        return self

    def set_block_contents(self, overrides: Mapping[str, str | None]) -> "PromptBuilder":
        for block_id, content in overrides.items():
            self.set_block_content(block_id, content)
        return self

    def add_db_static_blocks(self, overrides: Mapping[str, "PromptBlockDefinition"]) -> "PromptBuilder":
        """Make tenant DB-only static blocks available before the selection is applied."""
        for block_id, override in overrides.items():
            if block_id in self.blocks or override.type != "static":
                continue
            if override.body is None:
                raise PromptBlockContractError(f"Static prompt block {block_id!r} has no body text")
            self.blocks[block_id] = override.body
        return self

    def set_selected_blocks(
        self,
        selected_block_ids: list[str],
        *,
        load_missing_known_blocks: bool = False,
    ) -> "PromptBuilder":
        """Render exactly the listed static blocks, in the listed order.

        With ``load_missing_known_blocks`` a listed registered static block outside
        the agent's defaults is loaded first. Any id that is still unavailable raises.
        """
        requested = validate_prompt_block_ids(selected_block_ids, field_name="block_ids")
        if load_missing_known_blocks:
            for block_id in requested:
                if block_id not in self.blocks:
                    self._add_registered_static_block(block_id)
        unknown = [block_id for block_id in requested if block_id not in self.blocks]
        if unknown:
            raise ValueError(f"Unknown static prompt block ids for agent {self.agent_name!r}: {unknown}")
        self.blocks = {block_id: self.blocks[block_id] for block_id in requested}
        return self

    def build(self) -> PromptResult:
        """Wrap each non-blank block in ``<block_id>`` tags and join them."""
        parts: list[str] = []
        blocks_used: list[str] = []
        for block_id, content in self.blocks.items():
            text = content.strip()
            if not text:
                continue
            parts.append(text if prompt_block_is_wrapped(block_id, text) else f"<{block_id}>\n{text}\n</{block_id}>")
            blocks_used.append(block_id)
        return PromptResult(prompt="\n\n".join(parts), blocks_used=tuple(blocks_used))


__all__ = [
    "PromptBuilder",
    "PromptResult",
    "build_prompt",
]
