"""User memory service."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, TypedDict, get_args
from uuid import UUID

from pydantic import AwareDatetime, BeforeValidator, Field
from sqlalchemy.ext.asyncio import AsyncSession

from framework.cancellation import OperationCancelled
from framework.database.base import (
    MemoryContentConflict,
    MemoryCreateResult,
    MemoryData,
    MemoryMutationData,
    validate_memory_reviewed_version,
)
from framework.database.connection import get_database
from framework.execution.runtime_partition import current_personal_scope_partition
from framework.logging.enhanced_logger import get_logger
from framework.memory.embedding import embed_memory_contents, embed_memory_query, resolve_memory_embedding_model
from framework.memory.listing import MemoryListPosition
from framework.memory.maintenance_progress import MaintenanceClaim, record_maintenance_application_in_session
from framework.memory.recall import ArchivalRecall, CoreRecall, MemoryListingPage, MemorySearchUnavailable
from framework.memory.store import MemoryStore
from framework.prompts.block_registry import invalidate_user_prompt_block_cache
from framework.security.redaction import redact_text
from framework.utils.datetime_utils import as_utc_aware
from framework.utils.prompt_read_budget import prompt_database_read
from framework.utils.validation import is_exact_str, require_iso_datetime_tz

logger = get_logger()

MemoryKind = Literal["core", "archival"]
Scope = Literal["user", "agent"]

MEMORY_KINDS: frozenset[str] = frozenset(get_args(MemoryKind))
MEMORY_SCOPES: frozenset[str] = frozenset(get_args(Scope))
MAX_MEMORY_CONTENT_CHARS = 4000
MAX_MEMORY_QUERY_CHARS = 500
MAX_MEMORY_OPERATIONS = 20


async def get_memory_store() -> MemoryStore:
    return MemoryStore(await get_database())


def validate_memory_expiry(value: str, *, field_name: str = "valid_until") -> datetime:
    """Parse an archival memory expiry: an exact ISO 8601 timestamp with a timezone offset or ``Z``."""
    return require_iso_datetime_tz(value, field_name=field_name)


def validate_memory_id(value: object) -> str:
    """Return ``value`` when it is a canonical lowercase hyphenated UUID string, as memory ids are issued."""
    if not isinstance(value, str) or not value:
        raise ValueError("memory id is required")
    try:
        parsed = UUID(value)
    except ValueError as e:
        raise ValueError(f"memory id {value!r} is not a UUID") from e
    if str(parsed) != value:
        raise ValueError(f"memory id {value!r} is not in canonical form; copy the id exactly as returned")
    return value


def format_memory_timestamp(value: datetime) -> str:
    """Render a stored memory timestamp (timestamptz) as ISO 8601 UTC ending in ``Z``.

    The wire form is the UTC wall clock with a ``Z`` suffix (never ``+00:00``), the version string clients send back.
    """
    return as_utc_aware(value).isoformat().removesuffix("+00:00") + "Z"


def parse_memory_version(value: object) -> datetime:
    """Parse ``expected_updated_at``: exactly the ``updated_at`` string a memory read returned.

    Returns the aware UTC instant the row stores, for comparison with its ``updated_at``.
    """
    message = "expected_updated_at must be the updated_at string a memory read returned, unchanged (UTC, ending in Z)"
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError(message)
    try:
        version = datetime.fromisoformat(value.removesuffix("Z"))
    except ValueError as e:
        raise ValueError(message) from e
    if version.tzinfo is not None or format_memory_timestamp(version) != value:
        raise ValueError(message)
    return as_utc_aware(version)


def _validate_expiry_input(value: object) -> object:
    return validate_memory_expiry(value) if isinstance(value, str) else value


# An archival memory's expiry: a timezone-qualified instant (a date in the content never expires a memory).
MemoryExpiry = Annotated[
    AwareDatetime | None,
    BeforeValidator(_validate_expiry_input),
    Field(description="Expiry for an archival memory: ISO 8601 timestamp with timezone, or null."),
]


@dataclass(frozen=True, slots=True)
class MemoryScopePartition:
    """An explicit Memory partition for work that outlives request context."""

    scope_partition_key: str | None

    def __post_init__(self) -> None:
        value = self.scope_partition_key
        if value is not None and (not isinstance(value, str) or not value or value != value.strip()):
            raise ValueError("scope_partition_key must be a non-empty exact string or null")


class _PartitionKwargs(TypedDict, total=False):
    scope_partition_key: str | None


def _resolved_partition_kwargs(partition: MemoryScopePartition | None) -> _PartitionKwargs:
    """Database partition kwargs: the explicit partition, else the request's personal partition (omitted when none)."""
    if partition is not None:
        return {"scope_partition_key": partition.scope_partition_key}
    runtime_partition = current_personal_scope_partition()
    return {"scope_partition_key": runtime_partition} if runtime_partition is not None else {}


@dataclass(kw_only=True)
class MemoryOperation:
    """One memory batch operation.

    ``set_valid_until`` is meaningful only on ``update``: false preserves the row's expiry, true replaces it with
    ``valid_until`` (null clears it).
    Updates and deletes require the reviewed row's ``expected_updated_at`` so a delayed review cannot erase a later
    edit.
    """

    action: Literal["add", "update", "delete"]
    id: str | None = None
    expected_updated_at: datetime | None = None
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
            self.id = validate_memory_id(self.id)
        validate_memory_reviewed_version(self.action, self.expected_updated_at)
        if self.kind is not None:
            self.kind = _validate_kind(self.kind)
        self.scope = _validate_scope(self.scope, self.agent_id)
        if self.valid_until is not None:
            if not isinstance(self.valid_until, datetime):
                raise ValueError("valid_until must be a datetime or null")
            self.valid_until = as_utc_aware(self.valid_until)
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
    if scope == "agent" and not is_exact_str(agent_id):
        raise ValueError("scope='agent' requires agent_id")
    if scope == "user" and agent_id is not None:
        raise ValueError("agent_id is only valid with scope='agent'")
    return scope  # type: ignore[return-value]


def _validate_content(content: str, kind: MemoryKind) -> None:
    if not isinstance(content, str) or not content.strip():
        raise ValueError("memory content is required")
    if len(content) > MAX_MEMORY_CONTENT_CHARS:
        raise ValueError(f"{kind} memory cannot exceed {MAX_MEMORY_CONTENT_CHARS} characters")


async def _embed_archival_content(content: str, kind: MemoryKind) -> tuple[list[float] | None, str | None]:
    """Embed archival content synchronously; core rows use keyword recall without vectors.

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
    stored_valid_until = as_utc_aware(valid_until) if valid_until is not None else None
    if checked_kind == "core" and stored_valid_until is not None:
        raise ValueError("valid_until is only supported for archival memory")
    store = await get_memory_store()
    content_embedding, embedding_model = await _embed_archival_content(content, checked_kind)
    result = await store.create_memory(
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
    invalidate_user_prompt_block_cache(user_id=user_id)
    return result


async def update_memory(
    user_id: str,
    memory_id: str,
    *,
    content: str | None = None,
    kind: MemoryKind | None = None,
    valid_until: datetime | None = None,
    set_valid_until: bool = False,
    source_conversation_id: str | None = None,
    clear_source_on_content_change: bool = False,
    partition: MemoryScopePartition | None = None,
    expected_updated_at: datetime | None = None,
    requesting_agent_id: str | None = None,
    enforce_agent_scope: bool = False,
) -> MemoryData | None:
    """Update one active memory row."""
    checked_memory_id = validate_memory_id(memory_id)
    checked_kind = _validate_kind(kind) if kind is not None else None
    if content is None and checked_kind is None and not set_valid_until:
        raise ValueError("at least one of content, kind, or valid_until is required")
    if expected_updated_at is not None:
        expected_updated_at = as_utc_aware(expected_updated_at)
    stored_valid_until = as_utc_aware(valid_until) if valid_until is not None else None
    store = await get_memory_store()
    partition_kwargs = _resolved_partition_kwargs(partition)
    if content is not None and checked_kind is not None and expected_updated_at is None and not enforce_agent_scope:
        # A full replacement with no version or ownership fence never reads the row first.
        final_content, final_kind = content, checked_kind
    else:
        existing = await store.get_memory(user_id, checked_memory_id, **partition_kwargs)
        if existing is None:
            return None
        if enforce_agent_scope and existing.scope == "agent" and existing.agent_id != requesting_agent_id:
            return None
        if expected_updated_at is not None and existing.updated_at != expected_updated_at:
            raise MemoryContentConflict("Memory changed. Recall it again before retrying.")
        final_content = content if content is not None else existing.content
        final_kind = checked_kind if checked_kind is not None else _validate_kind(existing.kind)
    if content is not None or checked_kind is not None:
        _validate_content(final_content, final_kind)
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
    result = await store.update_memory(
        user_id,
        checked_memory_id,
        content=content,
        kind=checked_kind,
        content_embedding=content_embedding,
        content_embedding_model=embedding_model,
        valid_until=stored_valid_until,
        set_valid_until=set_valid_until,
        source_conversation_id=source_conversation_id,
        clear_source_on_content_change=clear_source_on_content_change,
        expected_updated_at=expected_updated_at,
        requesting_agent_id=requesting_agent_id,
        enforce_agent_scope=enforce_agent_scope,
        **partition_kwargs,
    )
    if result is not None:
        invalidate_user_prompt_block_cache(user_id=user_id)
    return result


async def delete_memory(
    user_id: str,
    memory_id: str,
    *,
    requesting_agent_id: str | None = None,
    enforce_agent_scope: bool = False,
    partition: MemoryScopePartition | None = None,
) -> MemoryData | None:
    """Delete one memory row and its embedding; return it as it was, or None when no row matched."""
    checked_memory_id = validate_memory_id(memory_id)
    store = await get_memory_store()
    deleted = await store.delete_memory(
        user_id,
        checked_memory_id,
        requesting_agent_id=requesting_agent_id,
        enforce_agent_scope=enforce_agent_scope,
        **_resolved_partition_kwargs(partition),
    )
    if deleted is not None:
        invalidate_user_prompt_block_cache(user_id=user_id)
    return deleted


async def get_memory(
    user_id: str,
    memory_id: str,
    *,
    partition: MemoryScopePartition | None = None,
) -> MemoryData | None:
    """Return one memory row, or None when no row matches."""
    checked_memory_id = validate_memory_id(memory_id)
    store = await get_memory_store()
    return await store.get_memory(user_id, checked_memory_id, **_resolved_partition_kwargs(partition))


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
    after: MemoryListPosition | None = None,
    partition: MemoryScopePartition | None = None,
) -> list[MemoryData]:
    """List memories, expired archival rows included, under a user, agent, or all owned scopes."""
    db_scope, checked_kind = _resolve_list_filters(scope=scope, agent_id=agent_id, kind=kind)
    store = await get_memory_store()
    async with prompt_database_read(store.db):
        return await store.list_memories(
            user_id,
            scope=db_scope,
            agent_id=agent_id,
            kind=checked_kind,
            limit=limit,
            after=after,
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
    """Count memories, expired archival rows included, under a user, agent, or all owned scopes."""
    db_scope, checked_kind = _resolve_list_filters(scope=scope, agent_id=agent_id, kind=kind)
    store = await get_memory_store()
    return await store.count_memories(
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
    """List the core memories of one scope."""
    return await list_memories(user_id, scope=scope, agent_id=agent_id, kind="core", partition=partition)


async def list_prompt_core_memories(
    user_id: str,
    *,
    agent_id: str | None,
    include_user_core: bool,
    include_agent_core: bool,
    partition: MemoryScopePartition | None = None,
) -> list[MemoryData]:
    """Load enabled prompt memory scopes together; never retain mutable facts."""
    if not include_user_core and not (include_agent_core and agent_id):
        return []
    partition_kwargs = _resolved_partition_kwargs(partition)
    store = await get_memory_store()
    async with prompt_database_read(store.db):
        return await store.list_prompt_core_memories(
            user_id,
            agent_id=agent_id,
            include_user_core=include_user_core,
            include_agent_core=include_agent_core,
            **partition_kwargs,
        )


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
    store = await get_memory_store()
    return await store.select_archival_candidates(
        user_id,
        scope=checked_scope,
        agent_id=agent_id,
        query_embedding=query_embedding,
        query_embedding_model=query_embedding_model,
        limit=limit,
        **_resolved_partition_kwargs(partition),
    )


async def apply_memory_operations(
    user_id: str,
    operations: list[MemoryOperation],
    *,
    source_conversation_id: str | None = None,
    maintenance_claim: MaintenanceClaim | None = None,
    partition: MemoryScopePartition | None = None,
) -> list[MemoryData]:
    """Validate and atomically apply one bounded memory batch; return the rows it wrote, in operation order.

    An operation that breaks the shorthand row contract is left out (logged) and the rest apply in the same
    transaction with the embeddings computed once here. When every operation is left out, ``ShorthandMemoryError`` is
    raised and nothing is written. A ``maintenance_claim`` records its application in the same transaction.
    """
    if len(operations) > MAX_MEMORY_OPERATIONS:
        raise ValueError(f"memory operations cannot exceed {MAX_MEMORY_OPERATIONS} items")
    if not operations:
        return []

    touched_ids: set[str] = set()
    for operation in operations:
        if operation.id is None:
            continue
        if operation.id in touched_ids:
            raise ValueError(f"duplicate memory operation for id {operation.id}")
        touched_ids.add(operation.id)

    store = await get_memory_store()
    partition_kwargs = _resolved_partition_kwargs(partition)
    existing_rows = await store.get_memories(user_id, sorted(touched_ids), **partition_kwargs) if touched_ids else []
    existing_by_id = {memory.id: memory for memory in existing_rows}

    # Validate every target against the single bulk-loaded snapshot and collect
    # final archival content for the one embedding-provider batch below.
    expiries: list[tuple[datetime | None, bool]] = []
    archival_indices: list[int] = []
    archival_contents: list[str] = []
    for index, operation in enumerate(operations):
        valid_until, set_valid_until = operation.valid_until, operation.set_valid_until
        if operation.action == "add":
            assert operation.content is not None and operation.kind is not None
            final_content, final_kind = operation.content, operation.kind
        else:
            assert operation.id is not None
            existing = existing_by_id.get(operation.id)
            if existing is None:
                raise ValueError(f"memory operation target not found: {operation.id}")
            if existing.scope != operation.scope or existing.agent_id != operation.agent_id:
                raise ValueError(f"memory operation scope does not match existing row {operation.id}")
            final_content = operation.content if operation.content is not None else existing.content
            final_kind = operation.kind if operation.kind is not None else _validate_kind(existing.kind)
        if operation.action == "update":
            if operation.content is not None or operation.kind is not None:
                _validate_content(final_content, final_kind)
            if final_kind == "core":
                if valid_until is not None:
                    raise ValueError("valid_until is only supported for archival memory")
                set_valid_until = True
        expiries.append((valid_until, set_valid_until))
        if (
            operation.action != "delete"
            and final_kind == "archival"
            and (operation.action == "add" or operation.content is not None or operation.kind is not None)
        ):
            archival_indices.append(index)
            archival_contents.append(final_content)

    embeddings_by_index: dict[int, list[float]] = {}
    embedding_model: str | None = None
    if archival_contents:
        embedding_model = await resolve_memory_embedding_model()
        vectors = await embed_memory_contents(archival_contents, model=embedding_model)
        embeddings_by_index = dict(zip(archival_indices, vectors, strict=True))

    mutations = [
        MemoryMutationData(
            action=operation.action,
            id=operation.id,
            expected_updated_at=operation.expected_updated_at,
            scope=operation.scope,
            agent_id=operation.agent_id,
            kind=operation.kind,
            content=operation.content,
            source_conversation_id=(source_conversation_id if operation.action in {"add", "update"} else None),
            valid_until=valid_until,
            set_valid_until=set_valid_until,
            content_embedding=embeddings_by_index.get(index),
            content_embedding_model=(embedding_model if index in embeddings_by_index else None),
        )
        for index, (operation, (valid_until, set_valid_until)) in enumerate(zip(operations, expiries, strict=True))
    ]
    on_applied: Callable[[AsyncSession], Awaitable[None]] | None = None
    if maintenance_claim is not None:
        claim = maintenance_claim

        async def record_application(session: AsyncSession) -> None:
            await record_maintenance_application_in_session(session, claim, outcome="updated")

        on_applied = record_application
    result = await store.apply_memory_operations(user_id, mutations, on_applied=on_applied, **partition_kwargs)
    invalidate_user_prompt_block_cache(user_id=user_id)
    for rejected in result.rejected:
        operation = operations[rejected.operation_index]
        logger.warning(
            f"Memory operation left out of the batch: {rejected.reason}",
            event="memory_operation_rejected",
            data={
                "operation_index": rejected.operation_index,
                "action": operation.action,
                "memory_id": operation.id,
                "reason": redact_text(rejected.reason),
            },
        )
    return result.rows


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

    Returns ``None`` when the user has no unexpired archival memory in that scope union; that check runs before the
    query is embedded, so an empty store costs no provider call. An empty/whitespace query lists rows without
    embedding. A non-empty query that cannot be embedded raises ``MemorySearchUnavailable``: recall never answers a
    semantic question with keyword matches alone.

    ``min_score`` is the pre-fusion relevance floor on the semantic (cosine,
    0..1) branch ONLY; the keyword (FTS) branch is returned unfiltered, so a high
    floor never discards a strong keyword-only hit. The returned ``score`` is the
    fused score in the hybrid path and 1.0 in the empty-query listing.
    """
    store = await get_memory_store()
    partition_kwargs = _resolved_partition_kwargs(partition)
    if not await store.has_recallable_archival_memories(user_id, agent_id=agent_id, **partition_kwargs):
        return None
    search_text = query.strip()
    query_embedding: list[float] | None = None
    embedding_model: str | None = None
    if search_text:
        try:
            embedding_model = await resolve_memory_embedding_model()
            query_embedding = await embed_memory_query(search_text, model=embedding_model)
        except OperationCancelled:
            raise
        except Exception as exc:
            logger.warning(
                "Memory recall query could not be embedded",
                event="memory_recall_embedding_failed",
                data={"error_type": type(exc).__name__, "message": redact_text(str(exc))},
            )
            raise MemorySearchUnavailable(f"the memory embedding provider failed ({type(exc).__name__})") from exc
    return await store.recall_archival_memories(
        user_id,
        search_text,
        agent_id=agent_id,
        limit=limit,
        min_score=min_score,
        query_embedding=query_embedding,
        query_embedding_model=embedding_model,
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
    store = await get_memory_store()
    return await store.recall_core_memories(user_id, query, agent_id=agent_id, **_resolved_partition_kwargs(partition))


async def list_recallable_memories(
    user_id: str,
    *,
    agent_id: str | None,
    limit: int,
    after: tuple[datetime, str] | None = None,
    partition: MemoryScopePartition | None = None,
) -> MemoryListingPage:
    """One bounded, live page across all active memories this agent can recall for its user, after ``after``."""
    store = await get_memory_store()
    return await store.list_recallable_memories(
        user_id, agent_id=agent_id, limit=limit, after=after, **_resolved_partition_kwargs(partition)
    )
