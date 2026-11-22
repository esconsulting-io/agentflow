"""Memory guidance block: how to decode, ask about, and remember the user's internal shorthand.

Rendered when memory is on for the run and ``save_memory`` is callable, including for users with no
stored memories (``user_memory`` is omitted for them, so it cannot carry this).
"""

from __future__ import annotations

from framework.context.tool_context import get_memory_enabled
from framework.prompts.block_registry import SkipPromptBlockCache, prompt_block
from framework.prompts.catalog_block import tools_available

MEMORY_GUIDANCE = """\
- `Shorthand:` rows in your memory are the user's own definitions of their acronyms, nicknames, codenames, and \
jargon. Every comma-separated name before ` = `, including single letters and initials, is an alias for that \
meaning. Apply them directly without hedging or re-asking.
- Your memory holds every shorthand definition the user has given, so a term it does not define is unknown: ask \
about it under the ask-vs-proceed policy instead of searching for it. Call recall_memory for it only if your memory \
block reports omitted memories.
- When the user defines a term, save it as one core `Shorthand:` row with save_memory, then continue the request.
- When the user corrects a stored term or adds an alias for it, rewrite that row via save_memory's memory_id, \
keeping every name in the one row. Correct any other recalled memory the same way: saving changed text without \
memory_id adds a second memory beside the old one.
- Standard terms and ordinary words are not shorthand: do not look them up or ask what they mean."""


def _memory_guidance_available() -> bool:
    """Memory is on for the run and the agent can call ``save_memory``."""
    return get_memory_enabled() is True and tools_available("save_memory")


def _scope_key() -> str:
    return "memory_guidance:available" if _memory_guidance_available() else "memory_guidance:unavailable"


@prompt_block(
    name="memory_guidance",
    category="capabilities",
    configurable=True,
    ttl=3600,
    agent_cache_scope="shared",
    scope_key=_scope_key,
    description="How to decode, ask about, and remember the user's internal shorthand when memory tools are available.",
)
async def render() -> str:
    if not _memory_guidance_available():
        raise SkipPromptBlockCache("", reason="memory off or save_memory unavailable")
    return MEMORY_GUIDANCE
