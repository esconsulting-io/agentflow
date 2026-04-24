"""
PROMPT.py — dynamic prompt block template.

Copy this folder to prompts/<your_block_name>/ and:
1. Set ``name=`` in the decorator to match the folder name.
2. Implement ``render()`` to return the content the LLM should see.
3. Add an ``agent_name: str`` parameter if the rendered content should
   vary by agent — the framework detects the parameter via ``inspect``.

Return ``""`` to opt out of rendering this block for the current request
(e.g. when required context is missing).
"""

from __future__ import annotations

from framework.prompts.block_registry import prompt_block


@prompt_block(name="your_block_name", agent=["MainAgent"], ttl=300)
async def render() -> str:
    return "<example>replace me</example>"
