"""
PROMPT.py — dynamic prompt block template (copy-from-template only).

Copy this folder to prompts/dynamic/<your_block_name>/ and:
1. Uncomment the ``@prompt_block`` decorator below; while commented, this file
   does nothing if imported directly outside of discovery.
2. Implement ``render()`` to return the body text the LLM should see.
3. Add ``ctx: PromptContext`` if the rendered content needs request context.
4. Set ``ttl=`` when the block can be cached across requests.
5. Optionally restrict to one agent with ``agents=["YourAgent"]`` (omit for all).

AgentFlow validates, wraps, caches, orders, and injects the returned body.
Raise ``PromptBlockEmpty`` to omit this block for the current request.
"""

from __future__ import annotations

from agentflow_core.prompts.block_registry import (  # noqa: F401 — used after uncommenting decorator
    PromptContext,
    prompt_block,
)
from agentflow_core.prompts.errors import PromptBlockEmpty


# When copying this template, uncomment the decorator below and customize.
#
# @prompt_block(scope="conversation", tags=["context"], ttl=300)
async def render(ctx: PromptContext) -> str:
    if not ctx.user_id:
        raise PromptBlockEmpty()
    return f"agent: {ctx.agent_name}\nreplace me"
