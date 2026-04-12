from framework.context.tool_context import get_user_id
from framework.decorators.tool import tool
from framework.memory.memory_service import (
    BLOCK_SIZE_LIMITS,
    delete_memory_block,
    get_memory_block,
    update_memory_block,
)
from framework.memory.recall import search_archival_memory
from framework.memory.sleep_time import suppress_memory_creation


@tool(
    agent=[],
    name="update_memory",
    label="Remember",
    description=(
        "Update your memory about the current user. Your memory persists across "
        "conversations. Use this to remember important facts, preferences, corrections, "
        "and context about the user. Pass the COMPLETE updated memory content (not just "
        "the changes). Use block_type 'core' for durable preferences/identity (always "
        "visible to you) or 'archival' for specific facts like projects and accounts "
        "(searchable on demand)."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="brain",
)
async def update_memory(content: str, block_type: str = "core", **kwargs) -> str:
    """
    Args:
        content: The complete, updated memory block content.
        block_type: Either 'core' (durable, always visible) or 'archival' (specific, searchable).
    """
    if block_type not in BLOCK_SIZE_LIMITS:
        return f"Invalid block_type '{block_type}'. Use 'core' or 'archival'."
    user_id = get_user_id()
    try:
        await update_memory_block(user_id, content, block_type)
    except ValueError:
        limit = BLOCK_SIZE_LIMITS[block_type]
        return f"Memory too large. Keep it under {limit} characters — be more concise."
    conversation_id = kwargs.get("conversation_id")
    if conversation_id:
        suppress_memory_creation(conversation_id)
    return "Memory updated."


@tool(
    agent=[],
    name="recall_memory",
    label="Recall Memory",
    description=(
        "Search your memory for specific details about the current user. "
        "Returns matching facts based on your query. Use this when you need "
        "details about specific accounts, projects, deadlines, or past decisions. "
        "Pass an empty query to retrieve all stored details."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="brain",
)
async def recall_memory(query: str = "") -> str:
    """
    Args:
        query: Search text. Empty string returns all archival memory.
    """
    user_id = get_user_id()
    block = await get_memory_block(user_id, "archival")
    if not block or not block.content:
        return "No memories stored."
    results = search_archival_memory(block.content, query)
    if not results:
        return "No matching memories found."
    return "\n".join(results)


@tool(
    agent=[],
    name="delete_memory",
    label="Forget",
    description="Clear all memory about the current user. This permanently removes both core and archival memory.",
    tags=["memory", "internal"],
    group="Memory",
    icon="brain",
)
async def delete_memory() -> str:
    user_id = get_user_id()
    core_deleted = await delete_memory_block(user_id, "core")
    archival_deleted = await delete_memory_block(user_id, "archival")
    return "Memory cleared." if core_deleted or archival_deleted else "No memory to clear."
