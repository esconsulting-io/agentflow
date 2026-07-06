"""Core memory deltas saved after the conversation-start snapshot."""

from __future__ import annotations

from framework.prompts.block_registry import prompt_block
from framework.prompts.user_memory_snapshot import USER_MEMORY_DELTA_BLOCK_NAME, render_user_memory_delta


@prompt_block(name=USER_MEMORY_DELTA_BLOCK_NAME, scope="turn", tags=["reminder"], no_cache=True)
async def render() -> str:
    return await render_user_memory_delta()
