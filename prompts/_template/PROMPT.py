"""
PROMPT.py — dynamic prompt block template.

Copy this folder to prompts/<your_block_name>/ and implement render() to
return the content the LLM should see. Add an ``agent_name: str`` parameter
if the rendered content needs to vary by agent — the framework detects it
from the signature.

One function per folder. Block name is auto-inferred from the folder name
(with any leading ``N-`` prefix stripped) when loaded through the normal
discovery path. If you import this file directly (e.g., in a test), pass
``name=`` explicitly to avoid the function name being used instead.
"""

from __future__ import annotations

from framework.prompts.block_registry import prompt_block


@prompt_block(agent=["MainAgent"], ttl=300)
async def render() -> str:
    # Replace with your async content-building logic.
    # Return "" to opt out for this request (e.g. missing user context).
    return "<example>replace me</example>"
