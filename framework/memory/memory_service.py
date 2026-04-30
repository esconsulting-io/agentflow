"""User memory service.

Memory rows are scoped along a ``(subject_type, subject_id)`` tuple stored on
``memory_blocks``. The service exposes ``scope`` + ``agent_id`` to callers so
they don't need to know the storage encoding:

- ``scope="user"`` → ``subject_type="user"``, ``subject_id=user_id``.
  Cross-agent memory: every agent serving this user sees the same row.
- ``scope="agent"`` → ``subject_type="agent"``,
  ``subject_id=f"{user_id}:{agent_id}"``. Per-(user, agent) memory: only loaded
  when that specific agent is active.

``owner_user_id`` always equals ``user_id`` — it's about ownership/auth, not
scope.

- ``update_memory_block`` is last-write-wins and should only be used by
  internal callers that already own the merge decision.
- ``update_memory_block_with_cas`` is optimistic compare-and-set with no
  retry. Used by tool paths so two concurrent calls cannot silently clobber
  each other. Raises ``MemoryBlockConflict`` on conflict so the caller
  surfaces it to the LLM as a retry/refresh signal.
- ``update_memory_block_with_expected`` is explicit compare-and-set for API
  and SDK clients: callers pass the ``updated_at`` they read; ``None`` means
  create-only.
- ``cas_update_memory_blocks_atomic`` is compare-and-set on row presence +
  ``updated_at`` across multiple ``MemoryUpdate`` entries (any mix of
  scopes and block_types) in one transaction. Used by sleep-time so it
  never overwrites a user/agent edit (or insert) made during its LLM
  window, and so cross-block / cross-scope moves can't silently drop
  entries. Returns None on conflict.

Content is **full replace per block**, never a patch.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from framework.database.base import MemoryBlockData
from framework.database.connection import get_database
from framework.memory.recall import search_archival_memory, search_archival_memory_scored
from framework.prompts.block_registry import invalidate_user_prompt_block_cache

BLOCK_SIZE_LIMITS = {"core": 4000, "archival": 8000}
CORE_MAX_ENTRIES = 20

Scope = Literal["user", "agent"]


@dataclass(kw_only=True)
class MemoryUpdate:
    """One memory block update for atomic multi-block CAS.

    Keyword-only construction prevents the silent footgun of positional
    ``MemoryUpdate("core", "x", "agent", "agent-id")`` (which would land
    ``"agent"`` into ``expected_updated_at``).

    ``scope='agent'`` requires ``agent_id``; ``scope='user'`` rejects
    ``agent_id`` so callers can't accidentally drop scope and write to
    user-scope while thinking they're writing to agent-scope.

    ``expected_updated_at=None`` means "expect no row to exist"; a
    datetime means "expect a row with this ``updated_at``".
    """

    block_type: str
    content: str
    expected_updated_at: datetime | None = None
    scope: Scope = "user"
    agent_id: str | None = None

    def __post_init__(self) -> None:
        if self.scope == "agent" and not self.agent_id:
            raise ValueError("scope='agent' requires agent_id")
        if self.scope == "user" and self.agent_id is not None:
            raise ValueError("agent_id is only valid with scope='agent'")


class MemoryBlockConflict(RuntimeError):
    """Raised when a CAS-guarded memory write fails.

    Signals that another writer (another tab, another agent turn, the
    sleep-time path) updated the same block between the read and the
    write. The caller should re-read the current block and merge
    rather than retrying blindly.
    """


@dataclass(kw_only=True)
class MemoryRecallResult:
    """Structured archival-memory recall match."""

    content: str
    score: float
    block_type: str
    scope: Scope
    agent_id: str | None
    line_number: int
    updated_at: datetime


def _scope_to_subject(user_id: str, scope: Scope, agent_id: str | None) -> tuple[str, str]:
    """Translate caller vocabulary (``scope`` + ``agent_id``) to the storage key.

    ``user`` → ``("user", user_id)``. ``agent`` → ``("agent", "{user_id}:{agent_id}")``.
    Raises ``ValueError`` on agent-scope without ``agent_id``, on user-scope with
    a stray ``agent_id`` (the silent footgun), or on an unknown scope value.
    """
    if scope == "user":
        if agent_id is not None:
            raise ValueError("agent_id is only valid with scope='agent'")
        return "user", user_id
    if scope == "agent":
        if not agent_id:
            raise ValueError("scope='agent' requires agent_id")
        return "agent", f"{user_id}:{agent_id}"
    raise ValueError(f"unknown scope {scope!r}; expected 'user' or 'agent'")


def _validate_block_content(content: str, block_type: str) -> None:
    if block_type not in BLOCK_SIZE_LIMITS:
        raise ValueError(f"unknown block_type {block_type!r}; expected one of {sorted(BLOCK_SIZE_LIMITS)}")
    limit = BLOCK_SIZE_LIMITS[block_type]
    if len(content) > limit:
        raise ValueError(f"Memory block exceeds maximum size ({limit} chars)")
    if block_type == "core":
        entry_count = sum(1 for line in content.splitlines() if line.strip())
        if entry_count > CORE_MAX_ENTRIES:
            raise ValueError(f"Core memory exceeds maximum entries ({CORE_MAX_ENTRIES})")


async def get_memory_block(
    user_id: str,
    block_type: str = "core",
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
) -> MemoryBlockData | None:
    subject_type, subject_id = _scope_to_subject(user_id, scope, agent_id)
    db = await get_database()
    return await db.get_memory_block(user_id, subject_type, subject_id, block_type)


async def update_memory_block(
    user_id: str,
    content: str,
    block_type: str = "core",
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
) -> MemoryBlockData:
    """Last-write-wins upsert. Kept for admin PUT paths; use
    ``update_memory_block_with_cas`` from the tool path instead.
    """
    _validate_block_content(content, block_type)
    subject_type, subject_id = _scope_to_subject(user_id, scope, agent_id)
    db = await get_database()
    result = await db.upsert_memory_block(user_id, subject_type, subject_id, block_type, content)
    if result is None:
        raise RuntimeError(f"upsert_memory_block returned None for user_id={user_id} block_type={block_type}")
    if block_type == "core":
        invalidate_user_prompt_block_cache()
    return result


async def update_memory_block_with_cas(
    user_id: str,
    content: str,
    block_type: str = "core",
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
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
    subject_type, subject_id = _scope_to_subject(user_id, scope, agent_id)
    db = await get_database()
    existing = await db.get_memory_block(user_id, subject_type, subject_id, block_type)
    expected_at = existing.updated_at if existing else None
    result = await db.upsert_memory_block(
        user_id,
        subject_type,
        subject_id,
        block_type,
        content,
        expected_updated_at=expected_at,
        check_cas=True,
    )
    if result is None:
        scope_label = f"{scope}:{agent_id}" if scope == "agent" else scope
        raise MemoryBlockConflict(f"memory block {block_type!r} ({scope_label}) was modified concurrently")
    if block_type == "core":
        invalidate_user_prompt_block_cache()
    return result


async def update_memory_block_with_expected(
    user_id: str,
    content: str,
    block_type: str = "core",
    *,
    expected_updated_at: datetime | None = None,
    scope: Scope = "user",
    agent_id: str | None = None,
) -> MemoryBlockData:
    """CAS upsert using an explicit caller-supplied ``updated_at`` expectation.

    ``expected_updated_at=None`` means "create this block only if it does not
    already exist." A datetime means "replace only if the existing row still
    has exactly that timestamp."
    """
    _validate_block_content(content, block_type)
    subject_type, subject_id = _scope_to_subject(user_id, scope, agent_id)
    db = await get_database()
    result = await db.upsert_memory_block(
        user_id,
        subject_type,
        subject_id,
        block_type,
        content,
        expected_updated_at=expected_updated_at,
        check_cas=True,
    )
    if result is None:
        scope_label = f"{scope}:{agent_id}" if scope == "agent" else scope
        raise MemoryBlockConflict(f"memory block {block_type!r} ({scope_label}) was modified concurrently")
    if block_type == "core":
        invalidate_user_prompt_block_cache()
    return result


async def list_memory_blocks(
    user_id: str,
    *,
    scope: Scope | Literal["all"] = "user",
    agent_id: str | None = None,
) -> list[MemoryBlockData]:
    """List memory blocks visible under a user, agent, or all owned scopes."""
    if scope != "agent" and agent_id is not None:
        raise ValueError("agent_id is only valid with scope='agent'")
    db = await get_database()
    if scope == "user":
        return await db.list_memory_blocks(user_id, subject_type="user", subject_id=user_id)
    if scope == "agent":
        _, subject_id = _scope_to_subject(user_id, "agent", agent_id)
        return await db.list_memory_blocks(user_id, subject_type="agent", subject_id=subject_id)
    if scope == "all":
        return await db.list_memory_blocks(user_id)
    raise ValueError(f"unknown scope {scope!r}; expected 'user', 'agent', or 'all'")


async def cas_update_memory_blocks_atomic(
    user_id: str,
    updates: list[MemoryUpdate],
) -> list[MemoryBlockData] | None:
    """CAS-update multiple blocks (any mix of scopes) in one transaction.

    Returns None if any CAS check fails — no writes are committed in that
    case. Prevents silent data loss when the LLM moves entries between
    blocks or scopes.
    """
    db_updates: list[tuple[str, str, str, str, datetime | None]] = []
    for upd in updates:
        _validate_block_content(upd.content, upd.block_type)
        subject_type, subject_id = _scope_to_subject(user_id, upd.scope, upd.agent_id)
        db_updates.append((subject_type, subject_id, upd.block_type, upd.content, upd.expected_updated_at))
    db = await get_database()
    result = await db.cas_update_memory_blocks_atomic(user_id, db_updates)
    if result is not None and any(upd.block_type == "core" for upd in updates):
        invalidate_user_prompt_block_cache()
    return result


async def delete_memory_block(
    user_id: str,
    block_type: str = "core",
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
) -> bool:
    subject_type, subject_id = _scope_to_subject(user_id, scope, agent_id)
    db = await get_database()
    deleted = await db.delete_memory_block(user_id, subject_type, subject_id, block_type)
    if deleted and block_type == "core":
        invalidate_user_prompt_block_cache()
    return deleted


async def recall_archival(
    user_id: str,
    query: str,
    *,
    agent_id: str | None = None,
) -> list[str] | None:
    """Return matching archival lines from user-scope, plus agent-scope when active.

    When ``agent_id`` is provided, both blocks are concatenated with a newline
    before scoring, so the LLM sees a single ranked list across scopes — matches
    the ``recall_memory`` tool semantics. ``[]`` for no matches, ``None`` when
    neither block exists.
    """
    user_block = await get_memory_block(user_id, "archival")
    user_content = user_block.content if user_block and user_block.content else ""
    agent_content = ""
    if agent_id:
        agent_block = await get_memory_block(user_id, "archival", scope="agent", agent_id=agent_id)
        if agent_block and agent_block.content:
            agent_content = agent_block.content
    if not user_content and not agent_content:
        return None
    combined = "\n".join(part for part in (user_content, agent_content) if part)
    return search_archival_memory(combined, query)


async def recall_archival_entries(
    user_id: str,
    query: str,
    *,
    agent_id: str | None = None,
    limit: int = 10,
) -> list[MemoryRecallResult]:
    """Structured archival recall across user scope plus optional agent scope."""
    blocks: list[tuple[Scope, str | None, MemoryBlockData]] = []
    if agent_id:
        user_block, agent_block = await asyncio.gather(
            get_memory_block(user_id, "archival"),
            get_memory_block(user_id, "archival", scope="agent", agent_id=agent_id),
        )
    else:
        user_block = await get_memory_block(user_id, "archival")
        agent_block = None

    if user_block and user_block.content:
        blocks.append(("user", None, user_block))
    if agent_id and agent_block and agent_block.content:
        blocks.append(("agent", agent_id, agent_block))
    if not blocks:
        return []

    results: list[MemoryRecallResult] = []
    for scope, scoped_agent_id, block in blocks:
        for match in search_archival_memory_scored(block.content, query, max_results=limit):
            results.append(
                MemoryRecallResult(
                    content=match.content,
                    score=match.score,
                    block_type=block.block_type,
                    scope=scope,
                    agent_id=scoped_agent_id,
                    line_number=match.line_number,
                    updated_at=block.updated_at,
                )
            )

    results.sort(key=lambda result: (-result.score, 0 if result.scope == "user" else 1, result.line_number))
    return results[:limit]
