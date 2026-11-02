"""User memory service."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BeforeValidator, Field

from framework.database.base import (
    MemoryContentConflict,
    MemoryCreateResult,
    MemoryData,
    MemoryMutationData,
    memory_prompt_line,
    memory_prompt_line_length,
)
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.execution.runtime_partition import current_personal_scope_partition
from framework.logging.enhanced_logger import get_logger
from framework.memory.embedding import embed_memory_contents, embed_memory_query, resolve_memory_embedding_model
from framework.memory.recall import ArchivalRecall, CoreRecall
from framework.prompts.block_registry import invalidate_user_prompt_block_cache
from framework.security.redaction import redact_text
from framework.utils.datetime_utils import as_utc_naive
from framework.utils.prompt_read_budget import prompt_database_read
from framework.utils.validation import require_iso_datetime_tz

logger = get_logger()

if TYPE_CHECKING:
    from framework.memory.maintenance_progress import MaintenanceClaim

MemoryKind = Literal["core", "archival"]
Scope = Literal["user", "agent"]

MEMORY_KINDS: frozenset[str] = frozenset({"core", "archival"})
MEMORY_SCOPES: frozenset[str] = frozenset({"user", "agent"})
MEMORY_CONTENT_LIMITS: dict[MemoryKind, int] = {"core": 4000, "archival": 4000}
MAX_MEMORY_CONTENT_CHARS = max(MEMORY_CONTENT_LIMITS.values())
MAX_MEMORY_QUERY_CHARS = 500
MAX_MEMORY_OPERATIONS = 20


def _validate_expiry_input(value: object) -> object:
    if isinstance(value, str):
        try:
            return require_iso_datetime_tz(value, field_name="valid_until", tool_name="memory")
        except ToolError as exc:
            raise ValueError(exc.message) from exc
    return value


# An archival memory's expiry: a timezone-qualified instant (a date in the content never expires a memory).
MemoryExpiry = Annotated[
    AwareDatetime | None,
    BeforeValidator(_validate_expiry_input),
    Field(description="Expiry for an archival memory: ISO 8601 timestamp with timezone, or null."),
]


def _runtime_partition_kwargs() -> dict[str, str | None]:
    partition = current_personal_scope_partition()
    return {"scope_partition_key": partition} if partition is not None else {}


@dataclass(frozen=True, slots=True)
class MemoryScopePartition:
    """An explicit Memory partition for work that outlives request context."""

    scope_partition_key: str | None

    def __post_init__(self) -> None:
        value = self.scope_partition_key
        if value is not None and (not isinstance(value, str) or not value or value != value.strip()):
            raise ValueError("scope_partition_key must be a non-empty exact string or null")


def _resolved_partition_kwargs(partition: MemoryScopePartition | None) -> dict[str, str | None]:
    if partition is None:
        return _runtime_partition_kwargs()
    return {"scope_partition_key": partition.scope_partition_key}


@dataclass(kw_only=True)
class MemoryOperation:
    """One memory batch operation.

    ``set_valid_until`` is meaningful only on ``update``: false preserves the row's expiry, true replaces it with
    ``valid_until`` (null clears it).
    """

    action: Literal["add", "update", "delete"]
    id: str | None = None
    content: str | None = None
    kind: MemoryKind | None = None
    scope: Scope = "user"
    agent_id: str | None = None
    valid_until: datetime | None = None
    set_valid_until: bool = False

    def __post_init__(self) -> None:
        if self.action not in ("add", "update", "delete"):
            raise ValueError(f"unknown memory operation action {self.action!r}")
        if type(self.set_valid_until) is not bool:
            raise ValueError("set_valid_until must be a boolean")
        if self.action != "update" and self.set_valid_until:
            raise ValueError("set_valid_until must be false for add and delete")
        if self.action == "update" and self.valid_until is not None and not self.set_valid_until:
            raise ValueError("updating valid_until requires set_valid_until=true")
        if self.id is not None:
            self.id = _validate_memory_id(self.id)
        if self.kind is not None:
            self.kind = _validate_kind(self.kind)
        self.scope = _validate_scope(self.scope, self.agent_id)
        if self.valid_until is not None:
            if not isinstance(self.valid_until, datetime):
                raise ValueError("valid_until must be a datetime or null")
            self.valid_until = as_utc_naive(self.valid_until)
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
            if self.kind == "core" and self.valid_until is not None:
                raise ValueError("valid_until is only supported for archival memory")
        elif self.action == "update":
            if self.id is None:
                raise ValueError("update memory operation requires id")
            if self.content is None and self.kind is None and not self.set_valid_until:
                raise ValueError("update memory operation requires content, kind, or valid_until")
        elif self.action == "delete":
            if self.id is None:
                raise ValueError("delete memory operation requires id")
            if self.content is not None:
                raise ValueError("delete content must be null")
            if self.kind is not None:
                raise ValueError("delete kind must be null")
            if self.valid_until is not None or self.set_valid_until:
                raise ValueError("delete valid_until must be null")


def _validate_kind(kind: str) -> MemoryKind:
    if not isinstance(kind, str) or kind not in MEMORY_KINDS:
        raise ValueError(f"invalid kind {kind!r}; expected one of {sorted(MEMORY_KINDS)}")
    return kind  # type: ignore[return-value]


def _validate_scope(scope: str, agent_id: str | None) -> Scope:
    if not isinstance(scope, str) or scope not in MEMORY_SCOPES:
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


async def _embed_archival_content(content: str, kind: MemoryKind) -> tuple[list[float] | None, str | None]:
    """Embed archival content synchronously; ``core`` rows are never searched.

    Raises if embedding fails so the write fails loudly rather than persisting an
    archival row with a NULL vector that hybrid recall would silently miss.
    """
    if kind != "archival":
        return None, None
    model = await resolve_memory_embedding_model()
    return (await embed_memory_contents([content], model=model))[0], model


async def create_memory(
    user_id: str,
    content: str,
    kind: MemoryKind = "core",
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
    source_conversation_id: str | None = None,
    valid_until: datetime | None = None,
    partition: MemoryScopePartition | None = None,
) -> MemoryCreateResult:
    """Create one memory row, or resolve to the existing row it duplicates; the result says which."""
    checked_kind = _validate_kind(kind)
    checked_scope = _validate_scope(scope, agent_id)
    _validate_content(content, checked_kind)
    stored_valid_until = as_utc_naive(valid_until) if valid_until is not None else None
    if checked_kind == "core" and stored_valid_until is not None:
        raise ValueError("valid_until is only supported for archival memory")
    db = await get_database()
    content_embedding, embedding_model = await _embed_archival_content(content, checked_kind)
    result = await db.create_memory(
        user_id,
        checked_scope,
        agent_id,
        checked_kind,
        content,
        content_embedding=content_embedding,
        content_embedding_model=embedding_model,
        source_conversation_id=source_conversation_id,
        valid_until=stored_valid_until,
        **_resolved_partition_kwargs(partition),
    )
    _invalidate_memory_prompt_cache(user_id)
    return result


async def update_memory(
    user_id: str,
    memory_id: str,
    *,
    content: str | None = None,
    kind: MemoryKind | None = None,
    valid_until: datetime | None = None,
    set_valid_until: bool = False,
    partition: MemoryScopePartition | None = None,
    expected_updated_at: datetime | None = None,
    requesting_agent_id: str | None = None,
    enforce_agent_scope: bool = False,
) -> MemoryData | None:
    """Update one active memory row."""
    checked_memory_id = _validate_memory_id(memory_id)
    checked_kind = _validate_kind(kind) if kind is not None else None
    if content is None and checked_kind is None and not set_valid_until:
        raise ValueError("at least one of content, kind, or valid_until is required")
    stored_valid_until = as_utc_naive(valid_until) if valid_until is not None else None
    db = await get_database()
    if expected_updated_at is not None and expected_updated_at.tzinfo is not None:
        raise ValueError("expected_updated_at must be the exact timezone-naive saved version")
    needs_existing = content is None or checked_kind is None or expected_updated_at is not None or enforce_agent_scope
    partition_kwargs = _resolved_partition_kwargs(partition)
    existing = await db.get_memory(user_id, checked_memory_id, **partition_kwargs) if needs_existing else None
    if needs_existing and existing is None:
        return None
    if existing is not None:
        if enforce_agent_scope and existing.scope == "agent" and existing.agent_id != requesting_agent_id:
            return None
        if expected_updated_at is not None and existing.updated_at != expected_updated_at:
            raise MemoryContentConflict("Memory changed. Recall it again before retrying.")
    if content is not None:
        content_kind = checked_kind
        if content_kind is None:
            if existing is None:
                return None
            content_kind = _validate_kind(existing.kind)
        _validate_content(content, content_kind)
    elif checked_kind is not None and existing is not None:
        _validate_content(existing.content, checked_kind)
    final_content = content if content is not None else existing.content  # type: ignore[union-attr]
    final_kind = checked_kind if checked_kind is not None else _validate_kind(existing.kind)  # type: ignore[union-attr]
    if final_kind == "core" and stored_valid_until is not None:
        raise ValueError("valid_until is only supported for archival memory")
    if final_kind == "core":
        stored_valid_until = None
        set_valid_until = True
    content_embedding, embedding_model = (
        await _embed_archival_content(final_content, final_kind)
        if content is not None or checked_kind is not None
        else (None, None)
    )
    result = await db.update_memory(
        user_id,
        checked_memory_id,
        content=content,
        kind=checked_kind,
        content_embedding=content_embedding,
        content_embedding_model=embedding_model,
        valid_until=stored_valid_until,
        set_valid_until=set_valid_until,
        expected_updated_at=expected_updated_at,
        requesting_agent_id=requesting_agent_id,
        enforce_agent_scope=enforce_agent_scope,
        **partition_kwargs,
    )
    if result is not None:
        _invalidate_memory_prompt_cache(user_id)
    return result


async def delete_memory(
    user_id: str,
    memory_id: str,
    *,
    requesting_agent_id: str | None = None,
    enforce_agent_scope: bool = False,
    partition: MemoryScopePartition | None = None,
) -> MemoryData | None:
    """Soft-delete one active memory row; return it as forgotten, or None when no active row matched."""
    checked_memory_id = _validate_memory_id(memory_id)
    db = await get_database()
    deleted = await db.delete_memory(
        user_id,
        checked_memory_id,
        requesting_agent_id=requesting_agent_id,
        enforce_agent_scope=enforce_agent_scope,
        **_resolved_partition_kwargs(partition),
    )
    if deleted is not None:
        _invalidate_memory_prompt_cache(user_id)
    return deleted


async def get_memory(
    user_id: str,
    memory_id: str,
    *,
    partition: MemoryScopePartition | None = None,
) -> MemoryData | None:
    checked_memory_id = _validate_memory_id(memory_id)
    db = await get_database()
    return await db.get_memory(user_id, checked_memory_id, **_resolved_partition_kwargs(partition))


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
    partition: MemoryScopePartition | None = None,
) -> list[MemoryData]:
    """List active memories visible under a user, agent, or all owned scopes."""
    db_scope, checked_kind = _resolve_list_filters(scope=scope, agent_id=agent_id, kind=kind)
    db = await get_database()
    async with prompt_database_read(db):
        return await db.list_memories(
            user_id,
            scope=db_scope,
            agent_id=agent_id,
            kind=checked_kind,
            limit=limit,
            offset=offset,
            **_resolved_partition_kwargs(partition),
        )


async def count_memories(
    user_id: str,
    *,
    scope: Scope | Literal["all"] = "user",
    agent_id: str | None = None,
    kind: MemoryKind | None = None,
    partition: MemoryScopePartition | None = None,
) -> int:
    """Count active memories visible under a user, agent, or all owned scopes."""
    db_scope, checked_kind = _resolve_list_filters(scope=scope, agent_id=agent_id, kind=kind)
    db = await get_database()
    return await db.count_memories(
        user_id,
        scope=db_scope,
        agent_id=agent_id,
        kind=checked_kind,
        **_resolved_partition_kwargs(partition),
    )


async def list_core_memories(
    user_id: str,
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
    partition: MemoryScopePartition | None = None,
) -> list[MemoryData]:
    return await list_memories(user_id, scope=scope, agent_id=agent_id, kind="core", partition=partition)


async def select_archival_candidates(
    user_id: str,
    query_embedding: list[float],
    *,
    query_embedding_model: str,
    scope: Scope = "user",
    agent_id: str | None = None,
    limit: int,
    partition: MemoryScopePartition | None = None,
) -> list[MemoryData]:
    """Return the ``limit`` archival rows in one scope nearest ``query_embedding``.

    Used by sleep-time consolidation to bound the archival rows shown to the LLM:
    only the candidates most relevant to the conversation under review, instead
    of every archival row the user owns.
    """
    checked_scope = _validate_scope(scope, agent_id)
    db = await get_database()
    return await db.select_archival_candidates(
        user_id,
        scope=checked_scope,
        agent_id=agent_id,
        query_embedding=query_embedding,
        query_embedding_model=query_embedding_model,
        limit=limit,
        **_resolved_partition_kwargs(partition),
    )


def format_memory_contents_with_rows(
    memories: list[MemoryData], *, max_chars: int | None = None
) -> tuple[str, list[MemoryData]]:
    """Render memory rows as a compact prompt list, returning the rows included.

    The included rows are the ones whose complete content appears in the
    rendered text. Rows are never partially rendered: an oversized row is
    omitted so the caller can disclose it explicitly.
    """
    lines: list[str] = []
    included: list[MemoryData] = []
    used_chars = 0
    for memory in memories:
        content = memory.content.strip()
        line = memory_prompt_line(content)
        if max_chars is not None:
            separator_chars = 1 if lines else 0
            line_length = memory_prompt_line_length(content)
            if used_chars + separator_chars + line_length > max_chars:
                continue
            used_chars += separator_chars + line_length
        lines.append(line)
        included.append(memory)
    return "\n".join(lines), included


def format_memory_contents(memories: list[MemoryData], *, max_chars: int | None = None) -> str:
    """Render memory rows as a compact prompt list."""
    rendered, _included = format_memory_contents_with_rows(memories, max_chars=max_chars)
    return rendered


async def apply_memory_operations(
    user_id: str,
    operations: list[MemoryOperation],
    *,
    source_conversation_id: str | None = None,
    maintenance_claim: "MaintenanceClaim | None" = None,
    partition: MemoryScopePartition | None = None,
) -> list[MemoryData]:
    """Validate and atomically apply one bounded memory batch."""
    if len(operations) > MAX_MEMORY_OPERATIONS:
        raise ValueError(f"memory operations cannot exceed {MAX_MEMORY_OPERATIONS} items")
    if not operations:
        return []

    touched_ids: set[str] = set()
    canonical_ids: list[str | None] = []
    for operation in operations:
        checked_operation_id: str | None = None
        if operation.action in {"update", "delete"}:
            assert operation.id is not None
            checked_memory_id = operation.id
            checked_operation_id = checked_memory_id
            if checked_memory_id in touched_ids:
                raise ValueError(f"duplicate memory operation for id {checked_memory_id}")
            touched_ids.add(checked_memory_id)
        canonical_ids.append(checked_operation_id)

    db = await get_database()
    partition_kwargs = _resolved_partition_kwargs(partition)
    existing_rows = await db.get_memories(user_id, sorted(touched_ids), **partition_kwargs) if touched_ids else []
    existing_by_id = {memory.id: memory for memory in existing_rows}

    # Validate every target against the single bulk-loaded snapshot and collect
    # final archival content for the one embedding-provider batch below.
    archival_indices: list[int] = []
    archival_contents: list[str] = []
    for index, operation in enumerate(operations):
        final_content: str | None = None
        final_kind: MemoryKind | None = None
        if operation.action == "add":
            final_content, final_kind = operation.content, operation.kind
        elif operation.action == "update":
            assert operation.id is not None
            checked_memory_id = operation.id
            checked_kind = operation.kind
            existing = existing_by_id.get(checked_memory_id)
            if existing is None:
                raise ValueError(f"memory operation target not found: {checked_memory_id}")
            if existing.scope != operation.scope or existing.agent_id != operation.agent_id:
                raise ValueError(f"memory operation scope does not match existing row {checked_memory_id}")
            if operation.content is not None and checked_kind is not None:
                _validate_content(operation.content, checked_kind)
            elif operation.content is not None:
                _validate_content(operation.content, _validate_kind(existing.kind))
            elif checked_kind is not None:
                _validate_content(existing.content, checked_kind)
            final_content = operation.content if operation.content is not None else existing.content
            final_kind = checked_kind if checked_kind is not None else _validate_kind(existing.kind)
            if final_kind == "core" and operation.valid_until is not None:
                raise ValueError("valid_until is only supported for archival memory")
            if final_kind == "core":
                operation.valid_until = None
                operation.set_valid_until = True
        elif operation.action == "delete":
            assert operation.id is not None
            checked_memory_id = operation.id
            existing = existing_by_id.get(checked_memory_id)
            if existing is None:
                raise ValueError(f"memory operation target not found: {checked_memory_id}")
            if existing.scope != operation.scope or existing.agent_id != operation.agent_id:
                raise ValueError(f"memory operation scope does not match existing row {checked_memory_id}")
        if final_kind == "archival" and (
            operation.action == "add" or operation.content is not None or operation.kind is not None
        ):
            assert final_content is not None
            archival_indices.append(index)
            archival_contents.append(final_content)

    embeddings_by_index: dict[int, list[float]] = {}
    embedding_model: str | None = None
    if archival_contents:
        embedding_model = await resolve_memory_embedding_model()
        vectors = await embed_memory_contents(archival_contents, model=embedding_model)
        embeddings_by_index = dict(zip(archival_indices, vectors, strict=True))

    mutations: list[MemoryMutationData] = []
    for index, (operation, canonical_id) in enumerate(zip(operations, canonical_ids, strict=True)):
        mutations.append(
            MemoryMutationData(
                action=operation.action,
                id=canonical_id,
                scope=operation.scope,
                agent_id=operation.agent_id,
                kind=operation.kind,
                content=operation.content,
                source_conversation_id=(source_conversation_id if operation.action in {"add", "update"} else None),
                valid_until=operation.valid_until,
                set_valid_until=operation.set_valid_until,
                content_embedding=embeddings_by_index.get(index),
                content_embedding_model=(embedding_model if index in embeddings_by_index else None),
            )
        )
    operation_results = await db.apply_memory_operations(
        user_id,
        mutations,
        maintenance_claim=maintenance_claim,
        **partition_kwargs,
    )
    _invalidate_memory_prompt_cache(user_id)
    return operation_results


async def recall_archival_matches(
    user_id: str,
    query: str,
    *,
    agent_id: str | None = None,
    limit: int,
    min_score: float,
    partition: MemoryScopePartition | None = None,
) -> ArchivalRecall | None:
    """Structured hybrid archival recall across user scope plus optional agent scope.

    Returns ``None`` when the user has no active archival memory in that scope union; that check runs before the
    query is embedded, so an empty store costs no provider call.

    ``min_score`` is the pre-fusion relevance floor on the semantic (cosine,
    0..1) branch ONLY; the keyword (FTS) branch is returned unfiltered, so a high
    floor never discards a strong keyword-only hit. The returned ``score`` is the
    fused/branch score for whichever path produced a match and is NOT comparable
    across the hybrid, keyword-degraded, and empty-query ("view all") paths.
    """
    db = await get_database()
    partition_kwargs = _resolved_partition_kwargs(partition)
    if not await db.has_recallable_archival_memories(user_id, agent_id=agent_id, **partition_kwargs):
        return None
    # Embed the query for the semantic branch; empty/whitespace queries are the
    # "view all" path and skip the vector branch. A read-path embedding failure
    # degrades to keyword-only recall, which the result reports as
    # search="keyword_only" so callers can tell a miss from an outage.
    # Writes still fail loudly — they must never persist a NULL archival vector.
    search_text = query.strip()
    query_embedding: list[float] | None = None
    embedding_model: str | None = None
    if search_text:
        try:
            embedding_model = await resolve_memory_embedding_model()
            query_embedding = await embed_memory_query(search_text, model=embedding_model)
        except Exception as exc:  # noqa: BLE001 — degrade to keyword-only when the embedder is unavailable
            logger.warning(
                "archival recall query embedding failed; falling back to keyword-only",
                event="memory_recall_embedding_failed",
                data={"error_type": type(exc).__name__, "message": redact_text(str(exc))},
            )
    return await db.recall_archival_memories(
        user_id,
        search_text,
        agent_id=agent_id,
        limit=limit,
        min_score=min_score,
        query_embedding=query_embedding,
        query_embedding_model=embedding_model if query_embedding is not None else None,
        **partition_kwargs,
    )


async def recall_core_matches(
    user_id: str,
    query: str,
    *,
    agent_id: str | None = None,
    partition: MemoryScopePartition | None = None,
) -> CoreRecall:
    """Core memories (user scope plus optional agent scope) that keyword-match ``query``; all of them when empty."""
    db = await get_database()
    return await db.recall_core_memories(user_id, query, agent_id=agent_id, **_resolved_partition_kwargs(partition))
