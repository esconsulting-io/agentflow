"""User memory service.

Writer contract:
- ``update_memory_block`` is last-write-wins. Used by the ``update_memory``
  tool and ``PUT /memory/blocks/{block_type}``. Always persists.
- ``cas_update_memory_blocks_atomic`` is compare-and-set on row presence +
  ``updated_at`` across multiple blocks in one transaction. Used by
  sleep-time so it never overwrites a user/agent edit (or insert) made
  during its LLM window, and so cross-block moves can't silently drop
  entries. Returns None on conflict.

Content is **full replace per block**, never a patch.
"""

from datetime import datetime

from framework.database.base import MemoryBlockData
from framework.database.connection import get_database
from framework.memory.recall import search_archival_memory
from framework.prompts.block_registry import invalidate_user_prompt_block_cache

BLOCK_SIZE_LIMITS = {"core": 4000, "archival": 8000}
CORE_MAX_ENTRIES = 20


def _validate_block_content(content: str, block_type: str) -> None:
    limit = BLOCK_SIZE_LIMITS[block_type]
    if len(content) > limit:
        raise ValueError(f"Memory block exceeds maximum size ({limit} chars)")
    if block_type == "core":
        entry_count = sum(1 for line in content.splitlines() if line.strip())
        if entry_count > CORE_MAX_ENTRIES:
            raise ValueError(f"Core memory exceeds maximum entries ({CORE_MAX_ENTRIES})")


async def get_memory_block(user_id: str, block_type: str = "core") -> MemoryBlockData | None:
    db = await get_database()
    return await db.get_memory_block(user_id, "user", user_id, block_type)


async def update_memory_block(
    user_id: str,
    content: str,
    block_type: str = "core",
) -> MemoryBlockData:
    _validate_block_content(content, block_type)
    db = await get_database()
    result = await db.upsert_memory_block(user_id, "user", user_id, block_type, content)
    if result is None:
        raise RuntimeError(f"upsert_memory_block returned None for user_id={user_id} block_type={block_type}")
    if block_type == "core":
        invalidate_user_prompt_block_cache()
    return result


async def cas_update_memory_blocks_atomic(
    user_id: str,
    updates: list[tuple[str, str, datetime | None]],
) -> list[MemoryBlockData] | None:
    """CAS-update multiple blocks in one transaction. None if any CAS fails.

    Prevents silent data loss when the LLM moves entries between blocks —
    both succeed together or neither is committed.
    """
    for block_type, content, _expected in updates:
        _validate_block_content(content, block_type)
    db = await get_database()
    result = await db.cas_update_memory_blocks_atomic(user_id, "user", user_id, updates)
    if result is not None and any(block_type == "core" for block_type, *_ in updates):
        invalidate_user_prompt_block_cache()
    return result


async def delete_memory_block(user_id: str, block_type: str = "core") -> bool:
    db = await get_database()
    deleted = await db.delete_memory_block(user_id, "user", user_id, block_type)
    if deleted and block_type == "core":
        invalidate_user_prompt_block_cache()
    return deleted


async def recall_archival(user_id: str, query: str) -> list[str] | None:
    """Return matching archival lines, [] if no matches, or None if no block exists."""
    block = await get_memory_block(user_id, "archival")
    if not block or not block.content:
        return None
    return search_archival_memory(block.content, query)
