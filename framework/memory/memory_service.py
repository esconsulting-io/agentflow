"""User memory service."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from framework.database.base import MemoryData, MemoryMutationData
from framework.database.connection import get_database
from framework.prompts.block_registry import invalidate_user_prompt_block_cache

MemoryKind = Literal["core", "archival"]
Scope = Literal["user", "agent"]

MEMORY_KINDS: frozenset[str] = frozenset({"core", "archival"})
MEMORY_SCOPES: frozenset[str] = frozenset({"user", "agent"})
MEMORY_CONTENT_LIMITS: dict[MemoryKind, int] = {"core": 4000, "archival": 8000}
MAX_MEMORY_CONTENT_CHARS = max(MEMORY_CONTENT_LIMITS.values())
MAX_MEMORY_QUERY_CHARS = 500
CORE_MEMORY_PROMPT_MAX_CHARS = 12000


@dataclass(kw_only=True)
class MemoryRecallResult:
    """Structured archival-memory recall match."""

    id: str
    content: str
    score: float
    kind: MemoryKind
    scope: Scope
    agent_id: str | None
    updated_at: datetime


@dataclass(kw_only=True)
class MemoryOperation:
    """One sleep-time memory operation."""

    action: Literal["add", "update", "delete"]
    id: str | None = None
    content: str | None = None
    kind: MemoryKind | None = None
    scope: Scope = "user"
    agent_id: str | None = None

    def __post_init__(self) -> None:
        if self.action not in {"add", "update", "delete"}:
            raise ValueError(f"unknown memory operation action {self.action!r}")
        if self.id is not None:
            self.id = _validate_memory_id(self.id)
        if self.kind is not None:
            self.kind = _validate_kind(self.kind)
        self.scope = _validate_scope(self.scope, self.agent_id)
        if self.content is not None and (not isinstance(self.content, str) or not self.content.strip()):
            raise ValueError("memory content is required")

        if self.action == "add":
            if self.id is not None:
                raise ValueError("add memory operation must not include id")
            if self.kind is None:
                raise ValueError("add memory operation requires kind")
            if self.content is None:
                raise ValueError("add memory operation requires content")
            _validate_content(self.content, self.kind)
        elif self.action == "update":
            if self.id is None:
                raise ValueError("update memory operation requires id")
            if self.content is None and self.kind is None:
                raise ValueError("update memory operation requires content or kind")
        elif self.action == "delete":
            if self.id is None:
                raise ValueError("delete memory operation requires id")
            if self.content is not None:
                raise ValueError("delete content must be null")
            if self.kind is not None:
                raise ValueError("delete kind must be null")


def _validate_kind(kind: str) -> MemoryKind:
    if kind not in MEMORY_KINDS:
        raise ValueError(f"invalid kind {kind!r}; expected one of {sorted(MEMORY_KINDS)}")
    return kind  # type: ignore[return-value]


def _validate_scope(scope: str, agent_id: str | None) -> Scope:
    if scope not in MEMORY_SCOPES:
        raise ValueError(f"invalid scope {scope!r}; expected one of {sorted(MEMORY_SCOPES)}")
    if scope == "agent" and (not isinstance(agent_id, str) or not agent_id or agent_id != agent_id.strip()):
        raise ValueError("scope='agent' requires agent_id")
    if scope == "user" and agent_id is not None:
        raise ValueError("agent_id is only valid with scope='agent'")
    return scope  # type: ignore[return-value]


def _validate_content(content: str, kind: MemoryKind) -> None:
    if not isinstance(content, str) or not content.strip():
        raise ValueError("memory content is required")
    limit = MEMORY_CONTENT_LIMITS[kind]
    if len(content) > limit:
        raise ValueError(f"{kind} memory cannot exceed {limit} characters")


def _validate_memory_id(memory_id: str) -> str:
    if not isinstance(memory_id, str) or not memory_id:
        raise ValueError("memory_id must be a UUID string")
    try:
        parsed = UUID(memory_id)
    except ValueError as e:
        raise ValueError("memory_id must be a UUID string") from e
    return str(parsed)


def _invalidate_memory_prompt_cache(user_id: str) -> None:
    invalidate_user_prompt_block_cache(user_id=user_id)


async def create_memory(
    user_id: str,
    content: str,
    kind: MemoryKind = "core",
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
) -> MemoryData:
    """Create one memory row."""
    checked_kind = _validate_kind(kind)
    checked_scope = _validate_scope(scope, agent_id)
    _validate_content(content, checked_kind)
    db = await get_database()
    result = await db.create_memory(user_id, checked_scope, agent_id, checked_kind, content)
    _invalidate_memory_prompt_cache(user_id)
    return result


async def update_memory(
    user_id: str,
    memory_id: str,
    *,
    content: str | None = None,
    kind: MemoryKind | None = None,
) -> MemoryData | None:
    """Update one active memory row."""
    checked_memory_id = _validate_memory_id(memory_id)
    checked_kind = _validate_kind(kind) if kind is not None else None
    if content is None and checked_kind is None:
        raise ValueError("at least one of content or kind is required")
    db = await get_database()
    needs_existing = (content is not None and checked_kind is None) or (content is None and checked_kind is not None)
    existing = await db.get_memory(user_id, checked_memory_id) if needs_existing else None
    if needs_existing and existing is None:
        return None
    if content is not None:
        content_kind = checked_kind
        if content_kind is None:
            if existing is None:
                return None
            content_kind = _validate_kind(existing.kind)
        _validate_content(content, content_kind)
    elif checked_kind is not None and existing is not None:
        _validate_content(existing.content, checked_kind)
    result = await db.update_memory(user_id, checked_memory_id, content=content, kind=checked_kind)
    if result is not None:
        _invalidate_memory_prompt_cache(user_id)
    return result


async def delete_memory(user_id: str, memory_id: str) -> bool:
    """Soft-delete one active memory row."""
    checked_memory_id = _validate_memory_id(memory_id)
    db = await get_database()
    deleted = await db.delete_memory(user_id, checked_memory_id)
    if deleted:
        _invalidate_memory_prompt_cache(user_id)
    return deleted


async def get_memory(user_id: str, memory_id: str) -> MemoryData | None:
    checked_memory_id = _validate_memory_id(memory_id)
    db = await get_database()
    return await db.get_memory(user_id, checked_memory_id)


def _resolve_list_filters(
    *,
    scope: Scope | Literal["all"],
    agent_id: str | None,
    kind: MemoryKind | None,
) -> tuple[str | None, str | None]:
    checked_kind = _validate_kind(kind) if kind is not None else None
    if scope == "all":
        if agent_id is not None:
            raise ValueError("agent_id is only valid with scope='agent'")
        db_scope = None
    else:
        db_scope = _validate_scope(scope, agent_id)
    return db_scope, checked_kind


async def list_memories(
    user_id: str,
    *,
    scope: Scope | Literal["all"] = "user",
    agent_id: str | None = None,
    kind: MemoryKind | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[MemoryData]:
    """List active memories visible under a user, agent, or all owned scopes."""
    db_scope, checked_kind = _resolve_list_filters(scope=scope, agent_id=agent_id, kind=kind)
    db = await get_database()
    return await db.list_memories(
        user_id,
        scope=db_scope,
        agent_id=agent_id,
        kind=checked_kind,
        limit=limit,
        offset=offset,
    )


async def count_memories(
    user_id: str,
    *,
    scope: Scope | Literal["all"] = "user",
    agent_id: str | None = None,
    kind: MemoryKind | None = None,
) -> int:
    """Count active memories visible under a user, agent, or all owned scopes."""
    db_scope, checked_kind = _resolve_list_filters(scope=scope, agent_id=agent_id, kind=kind)
    db = await get_database()
    return await db.count_memories(user_id, scope=db_scope, agent_id=agent_id, kind=checked_kind)


async def list_core_memories(
    user_id: str,
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
) -> list[MemoryData]:
    return await list_memories(user_id, scope=scope, agent_id=agent_id, kind="core")


def format_memory_contents(memories: list[MemoryData], *, max_chars: int | None = None) -> str:
    """Render memory rows as a compact prompt list."""
    lines: list[str] = []
    used_chars = 0
    for memory in memories:
        content = memory.content.strip()
        line = content if content.startswith("- ") else f"- {content}"
        if max_chars is not None:
            separator_chars = 1 if lines else 0
            if used_chars + separator_chars + len(line) > max_chars:
                if not lines and max_chars > 0:
                    lines.append(line[:max_chars].rstrip())
                break
            used_chars += separator_chars + len(line)
        lines.append(line)
    return "\n".join(lines)


async def apply_memory_operations(user_id: str, operations: list[MemoryOperation]) -> list[MemoryData]:
    """Apply sleep-time operations against individual memory rows."""
    existing_by_id: dict[str, MemoryData | None] = {}
    touched_ids: set[str] = set()
    canonical_ids: list[str | None] = []

    async def _existing(memory_id: str) -> MemoryData | None:
        if memory_id not in existing_by_id:
            db = await get_database()
            existing_by_id[memory_id] = await db.get_memory(user_id, memory_id)
        return existing_by_id[memory_id]

    async def _validate_existing_scope(operation: MemoryOperation, memory_id: str) -> MemoryData:
        _validate_scope(operation.scope, operation.agent_id)
        existing = await _existing(memory_id)
        if existing is None:
            raise ValueError(f"memory operation target not found: {memory_id}")
        if existing.scope != operation.scope or existing.agent_id != operation.agent_id:
            raise ValueError(f"memory operation scope does not match existing row {memory_id}")
        return existing

    for operation in operations:
        checked_operation_id: str | None = None
        if operation.action == "add":
            assert operation.kind is not None
            assert operation.content is not None
            _validate_content(operation.content, operation.kind)
        elif operation.action == "update":
            assert operation.id is not None
            checked_memory_id = operation.id
            checked_operation_id = checked_memory_id
            if checked_memory_id in touched_ids:
                raise ValueError(f"duplicate memory operation for id {checked_memory_id}")
            touched_ids.add(checked_memory_id)
            checked_kind = operation.kind
            existing = await _validate_existing_scope(operation, checked_memory_id)
            if operation.content is not None and checked_kind is not None:
                _validate_content(operation.content, checked_kind)
            elif operation.content is not None:
                _validate_content(operation.content, _validate_kind(existing.kind))
            elif checked_kind is not None:
                _validate_content(existing.content, checked_kind)
        elif operation.action == "delete":
            assert operation.id is not None
            checked_memory_id = operation.id
            checked_operation_id = checked_memory_id
            if checked_memory_id in touched_ids:
                raise ValueError(f"duplicate memory operation for id {checked_memory_id}")
            touched_ids.add(checked_memory_id)
            await _validate_existing_scope(operation, checked_memory_id)
        else:
            raise ValueError(f"unknown memory operation action {operation.action!r}")
        canonical_ids.append(checked_operation_id)

    mutations = [
        MemoryMutationData(
            action=operation.action,
            id=canonical_id,
            scope=operation.scope,
            agent_id=operation.agent_id,
            kind=operation.kind,
            content=operation.content,
        )
        for operation, canonical_id in zip(operations, canonical_ids, strict=True)
    ]
    if not mutations:
        return []

    db = await get_database()
    results = await db.apply_memory_operations(user_id, mutations)
    _invalidate_memory_prompt_cache(user_id)
    return results


async def recall_archival(
    user_id: str,
    query: str,
    *,
    agent_id: str | None = None,
    limit: int = 10,
    min_score: float = 0.0,
) -> list[str] | None:
    """Return matching archival memories ranked by PG FTS."""
    entries = await recall_archival_entries(
        user_id,
        query,
        agent_id=agent_id,
        limit=limit,
        min_score=min_score,
    )
    if entries is None:
        return None
    return [entry.content for entry in entries]


async def recall_archival_entries(
    user_id: str,
    query: str,
    *,
    agent_id: str | None = None,
    limit: int = 10,
    min_score: float = 0.0,
) -> list[MemoryRecallResult] | None:
    """Structured archival recall across user scope plus optional agent scope."""
    db = await get_database()
    rows = await db.recall_archival_memories(
        user_id,
        query,
        agent_id=agent_id,
        limit=limit,
        min_score=min_score,
    )
    if rows is None:
        return None

    results: list[MemoryRecallResult] = []
    for row in rows:
        results.append(
            MemoryRecallResult(
                id=row.memory_id,
                content=row.content,
                score=row.score,
                kind=_validate_kind(row.kind),
                scope=_validate_scope(row.scope, row.agent_id),
                agent_id=row.agent_id,
                updated_at=row.updated_at,
            )
        )
    return results
