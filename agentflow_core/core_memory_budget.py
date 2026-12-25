"""The core memory budget: one token limit per scope, applied the same way when saving and when rendering.

A scope is the user, or one agent for that user. Its core memories render as one ``- <content>`` line each. The
budget counts each rendered line with the fixed tokenizer (``framework.utils.token_count``) plus one token per line
break, so a stored scope measures the same no matter which agent's model reads it. Saving rejects a write that
leaves its scope over the limit and larger than before; rendering shows the scope's rows, in order, that fit.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from agentflow_core.utils.token_count import count_text_tokens

if TYPE_CHECKING:
    from agentflow_core.database.base import MemoryData

# About 20,000 characters of English prose: cl100k_base averages roughly four characters per token.
CORE_MEMORY_SCOPE_MAX_TOKENS = 5_000


def core_memory_line(content: str) -> str:
    """The prompt line one core memory renders as."""
    stripped = content.strip()
    return stripped if stripped.startswith("- ") else f"- {stripped}"


def core_memory_scope_tokens(contents: Sequence[str]) -> int:
    """Budget tokens of one scope's core memories rendered as lines."""
    if not contents:
        return 0
    return sum(count_text_tokens(core_memory_line(content)) for content in contents) + len(contents) - 1


def core_memory_scope_outgrows_budget(*, before: Sequence[str], after: Sequence[str]) -> bool:
    """Whether a write leaves a scope over the budget and larger than it was.

    A scope already over the budget (for example after the budget shrank) still accepts writes that do not grow it.
    """
    after_tokens = core_memory_scope_tokens(after)
    return after_tokens > CORE_MEMORY_SCOPE_MAX_TOKENS and after_tokens > core_memory_scope_tokens(before)


def core_memories_within_budget(memories: Sequence[MemoryData]) -> tuple[str, list[MemoryData]]:
    """Render one scope's core memories in order, skipping each row that would overflow the budget.

    Returns the rendered lines and the rows they contain; a row is never partially rendered.
    """
    lines: list[str] = []
    included: list[MemoryData] = []
    used_tokens = 0
    for memory in memories:
        line = core_memory_line(memory.content)
        line_tokens = count_text_tokens(line) + (1 if lines else 0)
        if used_tokens + line_tokens > CORE_MEMORY_SCOPE_MAX_TOKENS:
            continue
        used_tokens += line_tokens
        lines.append(line)
        included.append(memory)
    return "\n".join(lines), included
