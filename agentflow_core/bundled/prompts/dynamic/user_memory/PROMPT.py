"""Live user + agent core memory context block."""

from __future__ import annotations

from agentflow_core.memory import prompt_memory
from agentflow_core.prompts.block_registry import prompt_block
from agentflow_core.prompts.user_memory import render_user_memory


@prompt_block(name="user_memory", no_cache=True, supports_evaluation=True)
async def render() -> str:
    return await render_user_memory(prompt_memory.list_prompt_core_memories)
