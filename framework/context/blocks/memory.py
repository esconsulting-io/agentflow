"""User memory context block — loads the agent's persistent memory about the current user."""

from __future__ import annotations

from framework.context.engine import context_block


# agent=[] matches all agents — an empty list is the wildcard convention
@context_block(agent=[], name="user_memory")
async def build_user_memory_block() -> str:
    from framework.context.tool_context import get_user_id
    from framework.database.connection import get_database

    user_id = get_user_id()
    if not user_id:
        return ""
    db = await get_database()
    block = await db.get_memory_block(user_id, "user", user_id, "core")
    if not block or not block.content.strip():
        return ""
    return f"<user_memory>\n{block.content}\n</user_memory>"
