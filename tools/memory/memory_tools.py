from framework.context.tool_context import get_user_id
from framework.decorators.tool import tool
from framework.memory.memory_service import MAX_BLOCK_SIZE, delete_user_memory, update_user_memory
from framework.memory.sleep_time import suppress_memory_creation


@tool(
    agent=[],
    name="update_memory",
    label="Remember",
    description=(
        "Update your memory about the current user. Your memory persists across conversations. "
        "Use this to remember important facts, preferences, corrections, and context about the user. "
        "Pass the COMPLETE updated memory content (not just the changes)."
    ),
    tags=["memory", "internal"],
    group="Memory",
    icon="brain",
)
async def update_memory(content: str, **kwargs) -> str:
    """
    Args:
        content: The complete, updated memory block content.
    """
    user_id = get_user_id()
    try:
        await update_user_memory(user_id, content)
    except ValueError:
        return f"Memory too large. Keep it under {MAX_BLOCK_SIZE} characters — be more concise."
    conversation_id = kwargs.get("conversation_id")
    if conversation_id:
        suppress_memory_creation(conversation_id)
    return "Memory updated."


@tool(
    agent=[],
    name="delete_memory",
    label="Forget",
    description="Clear your memory about the current user. This permanently removes all stored memory for this user.",
    tags=["memory", "internal"],
    group="Memory",
    icon="brain",
)
async def delete_memory() -> str:
    user_id = get_user_id()
    deleted = await delete_user_memory(user_id)
    return "Memory cleared." if deleted else "No memory to clear."
