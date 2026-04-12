from framework.database.base import MemoryBlockData
from framework.database.connection import get_database
from framework.prompts.block_registry import invalidate_user_prompt_block_cache

BLOCK_SIZE_LIMITS = {"core": 4000, "archival": 8000}


async def get_memory_block(user_id: str, block_type: str = "core") -> MemoryBlockData | None:
    db = await get_database()
    return await db.get_memory_block(user_id, "user", user_id, block_type)


async def update_memory_block(user_id: str, content: str, block_type: str = "core") -> MemoryBlockData:
    limit = BLOCK_SIZE_LIMITS[block_type]
    if len(content) > limit:
        raise ValueError(f"Memory block exceeds maximum size ({limit} chars)")
    db = await get_database()
    result = await db.upsert_memory_block(user_id, "user", user_id, block_type, content)
    if block_type == "core":
        invalidate_user_prompt_block_cache()
    return result


async def delete_memory_block(user_id: str, block_type: str = "core") -> bool:
    db = await get_database()
    deleted = await db.delete_memory_block(user_id, "user", user_id, block_type)
    if deleted and block_type == "core":
        invalidate_user_prompt_block_cache()
    return deleted
