"""User memory context block — loads core memory (always injected into system prompt)."""

from __future__ import annotations

from framework.prompts.block_registry import prompt_block


@prompt_block(name="user_memory", agent=[], tier="session", ttl=600)
async def build_user_memory_block() -> str:
    from framework.context.tool_context import get_user_id
    from framework.memory.memory_service import get_memory_block

    user_id = get_user_id()
    if not user_id:
        return ""
    block = await get_memory_block(user_id, "core")
    if not block or not block.content:
        return ""
    return f"<user_memory>\n{block.content}\n</user_memory>"
