"""
PROMPT.py — dynamic prompt block template.

Copy this folder to prompts/<your_block_name>/ and:
1. Implement ``render()`` to return the body text the LLM should see.
2. Add ``ctx: PromptContext`` if the rendered content needs request context.
3. Set ``ttl=`` when the block can be cached across requests.

AgentFlow validates, wraps, caches, orders, and injects the returned body.
Return ``None`` or ``""`` to skip this block for the current request.
"""

from __future__ import annotations

from framework.prompts.block_registry import PromptContext, prompt_block


@prompt_block(scope="conversation", tags=["context"], ttl=300)
async def render(ctx: PromptContext) -> str | None:
    return f"agent: {ctx.agent_name}\nreplace me"
