"""Conversation-pinned user + agent memory context block."""

from __future__ import annotations

from framework.prompts.block_registry import prompt_block
from framework.prompts.user_memory_snapshot import render_user_memory_snapshot


@prompt_block(name="user_memory", no_cache=True)
async def render() -> str:
    return await render_user_memory_snapshot()
