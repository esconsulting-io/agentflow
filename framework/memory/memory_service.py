"""User memory service.

Writer contract:
- ``update_memory_block`` is last-write-wins. Retained for
  ``PUT /memory/blocks/{block_type}`` where the caller explicitly wants
  last-write semantics (admin UI "save" buttons).
- ``update_memory_block_with_cas`` is optimistic compare-and-set with a
  single retry. Used by the ``update_memory`` tool path so two
  concurrent tool calls (e.g. two browser tabs) cannot silently clobber
  each other. Raises ``MemoryBlockConflict`` on persistent conflict so
  the caller surfaces it to the LLM as a retry/refresh signal.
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


class MemoryBlockConflict(RuntimeError):
    """Raised when a CAS-guarded memory write fails after its retry budget.

    Signals that another writer (another tab, another agent turn, the
    sleep-time path) updated the same block between the read and the
    write. The caller should re-read the current block and merge
    rather than retrying blindly.
    """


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
    """Last-write-wins upsert. Kept for admin PUT paths; use
    ``update_memory_block_with_cas`` from the tool path instead.
    """
    _validate_block_content(content, block_type)
    db = await get_database()
    result = await db.upsert_memory_block(user_id, "user", user_id, block_type, content)
    if result is None:
        raise RuntimeError(f"upsert_memory_block returned None for user_id={user_id} block_type={block_type}")
    if block_type == "core":
        invalidate_user_prompt_block_cache()
    return result


async def update_memory_block_with_cas(
    user_id: str,
    content: str,
    block_type: str = "core",
) -> MemoryBlockData:
    """CAS-guarded upsert. Fails loud on concurrent writes.

    Reads the current block's ``updated_at`` and attempts a single
    CAS upsert. On conflict, raises ``MemoryBlockConflict`` immediately
    so the tool caller can surface "memory was updated elsewhere" to
    the LLM — which will see the current state on the next turn and
    can reconcile its intended change against it.

    We intentionally do NOT retry: a retry would have to either
    (a) re-use the original stale ``content`` — which silently
    overwrites the concurrent writer, defeating the whole point of
    CAS; or (b) reconcile the caller's intent against the fresh state,
    which is a decision only the LLM can make. Option (a) is a bug,
    option (b) lives above this function.
    """
    _validate_block_content(content, block_type)
    db = await get_database()
    existing = await db.get_memory_block(user_id, "user", user_id, block_type)
    expected_at = existing.updated_at if existing else None
    result = await db.upsert_memory_block(
        user_id,
        "user",
        user_id,
        block_type,
        content,
        expected_updated_at=expected_at,
        check_cas=True,
    )
    if result is None:
        raise MemoryBlockConflict(f"memory block {block_type!r} was modified concurrently")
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
