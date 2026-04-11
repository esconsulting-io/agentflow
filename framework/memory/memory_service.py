from framework.database.base import MemoryBlockData
from framework.database.connection import get_database
from framework.prompts.block_registry import invalidate_user_prompt_block_cache

MAX_BLOCK_SIZE = 4000


async def get_user_memory(user_id: str) -> MemoryBlockData | None:
    db = await get_database()
    return await db.get_memory_block(user_id, "user", user_id, "core")


async def update_user_memory(user_id: str, content: str) -> MemoryBlockData:
    if len(content) > MAX_BLOCK_SIZE:
        raise ValueError(f"Memory block exceeds maximum size ({MAX_BLOCK_SIZE} chars)")
    db = await get_database()
    result = await db.upsert_memory_block(user_id, "user", user_id, "core", content)
    invalidate_user_prompt_block_cache()
    return result


async def delete_user_memory(user_id: str) -> bool:
    db = await get_database()
    deleted = await db.delete_memory_block(user_id, "user", user_id, "core")
    if deleted:
        invalidate_user_prompt_block_cache()
    return deleted
