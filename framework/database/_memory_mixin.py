# pyright: reportCallIssue=false, reportArgumentType=false
"""Memory row storage: CRUD, batch application, re-embedding, and hybrid recall over the ``memories`` table.

A memory row holds its own archival embedding, so deleting the row deletes the vector with it; every delete removes
the row.

An expired archival memory stays listable, readable, editable and deletable; recall and consolidation candidates
leave it out because its fact no longer holds.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any, Literal, cast as typing_cast
import uuid

from sqlalchemy import and_, case, desc, func, literal_column, or_, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from framework.database._mixin_contract import SessionHost
from framework.database._postgresql_helpers import FTS_QUERY_TSQUERY_SQL
from framework.database.base import (
    SHORTHAND_MEMORY_PREFIX,
    MemoryBatchResult,
    MemoryBudgetExceeded,
    MemoryContentConflict,
    MemoryCreateResult,
    MemoryData,
    MemoryEmbeddingModelChanged,
    MemoryMutationData,
    RejectedMemoryOperation,
    ShorthandMemoryError,
    shorthand_terms,
)
from framework.database.migration_models import Memory
from framework.logging.enhanced_logger import get_logger
from framework.memory.core_budget import CORE_MEMORY_SCOPE_MAX_TOKENS, core_memory_scope_outgrows_budget
from framework.memory.listing import MemoryListPosition
from framework.memory.recall import (
    ArchivalRecall,
    CoreRecall,
    MemoryListingPage,
    MemoryRecallMatch,
    fuse_archival_matches,
)
from framework.security.redaction import redact_text
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope

logger = get_logger()


# ``(scope, agent_id, kind, content, valid_until, content_embedding_model)``. A memory add reuses an existing row only
# on an exact key match; core keys carry no expiry or embedding model.
MemoryDuplicateKey = tuple[str, str | None, str, str, datetime | None, str | None]
# A core memory scope: ``("user", None)`` or ``("agent", agent_id)``.
CoreScopeKey = tuple[str, str | None]
# A ``Shorthand:`` row's case-folded names and canonical meaning.
ShorthandTerms = tuple[frozenset[str], str]
# Rows the re-embed job reads per provider request; each content is at most 4,000 characters.
ARCHIVAL_REEMBED_PAGE_SIZE = 32


# Shared WHERE predicate for the recall queries: unexpired rows, optionally restricted to one memory kind, in the
# user-or-matching-agent scope union. The agent-scope arm is guarded by ``CAST(:agent_id AS TEXT) IS NOT NULL`` so
# callers without an agent bind ``None`` and the OR collapses to the user-scope arm only. Every recall query
# f-string-embeds this so their scope semantics stay character-identical.
def _recall_scope_filter(kind: Literal["core", "archival"] | None = None) -> str:
    # ``kind`` is interpolated as a SQL literal, so only the two memory kinds are accepted.
    if kind not in (None, "core", "archival"):
        raise ValueError(f"Unknown memory kind {kind!r}")
    return f"""\
owner_user_id = :user_id
  AND scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS TEXT)
  {f"AND kind = '{kind}'" if kind is not None else ""}
  AND (valid_until IS NULL OR valid_until > CURRENT_TIMESTAMP)
  AND (
      scope = 'user'
      OR (
          CAST(:agent_id AS TEXT) IS NOT NULL
          AND scope = 'agent'
          AND agent_id = :agent_id
      )
  )"""


_ARCHIVAL_SCOPE_FILTER = _recall_scope_filter("archival")


# Keyword (FTS) branch. Empty query returns memories in stable scope-priority +
# updated_at order with score 1.0 (the score is meaningless for "view all" but
# the ranking still needs to be deterministic); the semantic branch is skipped
# in that case so this ordering stands alone.
#
# User-scope rows rank above agent-scope rows on score ties via the secondary
# sort key.
#
# No ``min_score`` floor is applied here: the floor lives on the semantic
# branch (``ARCHIVAL_VECTOR_SQL``) so a high threshold never discards a strong
# keyword-only hit, mirroring KB hybrid search.
ARCHIVAL_RECALL_SQL = f"""
SELECT
    id::text AS id,
    scope,
    agent_id,
    kind,
    content,
    source_conversation_id,
    valid_until,
    updated_at,
    CASE
        WHEN :query = '' THEN 1.0
        ELSE ts_rank(content_tsvector, {FTS_QUERY_TSQUERY_SQL})
    END AS score
FROM memories
WHERE {_ARCHIVAL_SCOPE_FILTER}
  AND (
      :query = ''
      OR content_tsvector @@ {FTS_QUERY_TSQUERY_SQL}
  )
ORDER BY
    score DESC,
    CASE WHEN scope = 'user' THEN 0 ELSE 1 END,
    updated_at DESC,
    id
LIMIT :limit
"""  # noqa: S608  # QRY-5[module-constant]: _ARCHIVAL_SCOPE_FILTER and FTS_QUERY_TSQUERY_SQL are module constants


# Core memories have no embeddings, so they are matched by keyword only. Every active core row in the scope union
# is returned with a ``matched`` flag (always true for an empty query): the caller keeps the matching rows and still
# learns whether any core memory exists. The row count is bounded by the per-scope core token budget.
CORE_RECALL_SQL = f"""
SELECT
    id::text AS id,
    scope,
    agent_id,
    kind,
    content,
    source_conversation_id,
    valid_until,
    updated_at,
    CASE
        WHEN :query = '' THEN 1.0
        ELSE COALESCE(ts_rank(content_tsvector, {FTS_QUERY_TSQUERY_SQL}), 0.0)
    END AS score,
    (:query = '' OR COALESCE(content_tsvector @@ {FTS_QUERY_TSQUERY_SQL}, false)) AS matched
FROM memories
WHERE {_recall_scope_filter("core")}
ORDER BY
    score DESC,
    CASE WHEN scope = 'user' THEN 0 ELSE 1 END,
    updated_at DESC,
    id
"""  # noqa: S608  # QRY-5[sql-builder]: FTS_QUERY_TSQUERY_SQL constant and _recall_scope_filter('core') fixed SQL


# Exact ranking within the authorized scope. The materialized boundary prevents
# a legal incremental-sort/HNSW plan from filtering a tenant-wide ANN sample.
# Compute distance only for this owner's live, matching-model rows, then apply
# the semantic floor and stable tie ordering. Keyword recall remains separate.
ARCHIVAL_VECTOR_SQL = f"""
WITH scoped AS MATERIALIZED (
    SELECT id::text AS id, scope, agent_id, kind, content,
           source_conversation_id, valid_until, updated_at,
           content_embedding <=> CAST(:query_embedding AS vector) AS distance
    FROM memories
    WHERE {_ARCHIVAL_SCOPE_FILTER}
      AND content_embedding IS NOT NULL
      AND content_embedding_model = :embedding_model
)
SELECT id, scope, agent_id, kind, content, source_conversation_id,
       valid_until, updated_at, (1 - distance) AS score
FROM scoped
WHERE (1 - distance) >= CAST(:min_score AS double precision)
ORDER BY distance, id
LIMIT :limit
"""  # noqa: S608  # QRY-5[module-constant]: _ARCHIVAL_SCOPE_FILTER is a module constant

# Sleep-time consolidation candidate selection: the unexpired archival rows in exactly one scope (``agent_id`` is
# NULL for user scope and matched exactly for agent scope) nearest the conversation slice's embedding.
ARCHIVAL_SCOPE_CANDIDATES_SQL = """
WITH scoped AS MATERIALIZED (
    SELECT id::text AS id, owner_user_id, scope, agent_id, kind, content,
           source_conversation_id, scope_partition_key, valid_until,
           content_embedding_model, created_at, updated_at,
           content_embedding <=> CAST(:query_embedding AS vector) AS distance
    FROM memories
    WHERE owner_user_id = :user_id
      AND scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS TEXT)
      AND kind = 'archival'
      AND content_embedding IS NOT NULL
      AND content_embedding_model = :embedding_model
      AND scope = :scope
      AND agent_id IS NOT DISTINCT FROM CAST(:agent_id AS TEXT)
      AND (valid_until IS NULL OR valid_until > CURRENT_TIMESTAMP)
)
SELECT id, owner_user_id, scope, agent_id, kind, content, source_conversation_id,
       scope_partition_key, valid_until, content_embedding_model, created_at, updated_at
FROM scoped
ORDER BY distance, id
LIMIT :limit
"""

# Archival rows, across every owner and partition, whose vector is missing or from another model.
_ARCHIVAL_NEEDS_EMBEDDING_SQL = """
kind = 'archival'
  AND (content_embedding IS NULL OR content_embedding_model IS DISTINCT FROM :embedding_model)
"""


def vector_literal(vector: list[float]) -> str:
    """Render a vector as a pgvector text literal for ``CAST(... AS vector)`` binds.

    The codebase has no SQLAlchemy vector type, so all vector I/O binds the text
    literal and casts (mirrors ``framework.knowledge.vectordb.pgvector_db``).
    """
    return "[" + ",".join(str(float(component)) for component in vector) + "]"


def _memory_duplicate_key(
    scope: str,
    agent_id: str | None,
    kind: str,
    content: str,
    valid_until: datetime | None,
    embedding_model: str | None,
) -> MemoryDuplicateKey:
    if kind == "core":
        return (scope, agent_id, kind, content, None, None)
    return (scope, agent_id, kind, content, valid_until, embedding_model)


def _log_memory_db_error(operation: str, error: SQLAlchemyError) -> None:
    logger.error(
        f"Memory {operation} failed",
        event="memory_db_error",
        data={"operation": operation, "error_type": type(error).__name__, "message": redact_text(str(error))},
    )


def _memory_to_data(row: Memory) -> MemoryData:
    return MemoryData(
        id=str(row.id),
        owner_user_id=row.owner_user_id,
        scope=row.scope,
        agent_id=row.agent_id,
        kind=row.kind,
        content=row.content,
        source_conversation_id=row.source_conversation_id,
        scope_partition_key=row.scope_partition_key,
        valid_until=row.valid_until,
        content_embedding_model=row.content_embedding_model,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _recall_match(row: Mapping[str, Any]) -> MemoryRecallMatch:
    return MemoryRecallMatch(
        id=row["id"],
        scope=row["scope"],
        agent_id=row["agent_id"],
        kind=row["kind"],
        content=row["content"],
        # Every recall query projects a concrete score; a NULL means the query regressed, so fail rather than coerce.
        score=float(row["score"]),
        updated_at=row["updated_at"],
        source_conversation_id=row["source_conversation_id"],
        valid_until=row["valid_until"],
    )


def _check_core_scope_growth(scope: str, *, before: Sequence[str], after: Sequence[str]) -> None:
    if core_memory_scope_outgrows_budget(before=before, after=after):
        raise MemoryBudgetExceeded(
            f"{scope} core memory budget of {CORE_MEMORY_SCOPE_MAX_TOKENS} tokens would be exceeded; "
            "delete or move an existing core memory to archival before adding this memory"
        )


def _scope_filter(scope: str, agent_id: str | None) -> Any:
    return and_(
        Memory.scope == scope,
        Memory.agent_id.is_(None) if agent_id is None else Memory.agent_id == agent_id,
    )


@dataclass(frozen=True, slots=True)
class _ShorthandWrite:
    """One added or rewritten row checked against the shorthand contract; ``memory_id`` is None for an add."""

    index: int
    memory_id: str | None
    scope: str
    agent_id: str | None
    content: str


class _MemoryMixin(SessionHost):
    async def get_memory(
        self,
        owner_user_id: str,
        memory_id: str,
        *,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> MemoryData | None:
        """Get a memory by id."""
        try:
            async with session_scope(self, session) as scoped:
                stmt = select(Memory).where(
                    Memory.owner_user_id == owner_user_id,
                    Memory.id == uuid.UUID(memory_id),
                    Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                )
                row = (await scoped.execute(stmt)).scalar_one_or_none()
                return _memory_to_data(row) if row else None
        except SQLAlchemyError as e:
            _log_memory_db_error("get", e)
            raise

    async def get_memories(
        self,
        owner_user_id: str,
        memory_ids: Sequence[str],
        *,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[MemoryData]:
        """Bulk-load user-owned memory rows by id."""
        if not memory_ids:
            return []
        try:
            async with session_scope(self, session) as scoped:
                stmt = (
                    select(Memory)
                    .prefix_with("/* memory_target_preload */")
                    .where(
                        Memory.owner_user_id == owner_user_id,
                        Memory.id.in_([uuid.UUID(memory_id) for memory_id in memory_ids]),
                        Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                    )
                    .order_by(Memory.id)
                )
                result = await scoped.execute(stmt)
                return [_memory_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            _log_memory_db_error("get_many", e)
            raise

    @staticmethod
    async def _write_memory_embeddings(
        session: AsyncSession,
        owner_user_id: str,
        writes: Sequence[tuple[Memory, list[float] | None, str | None]],
    ) -> None:
        """Set or clear memory embeddings in one statement in the same session.

        Vectors are written as pgvector text literals cast with
        ``CAST(... AS vector)`` — the codebase has no SQLAlchemy vector type, so
        all vector I/O goes through raw casts (mirrors ``pgvector_db``).
        """
        if not writes:
            return
        payload = [
            {
                "memory_id": str(memory.id),
                "embedding": vector_literal(embedding) if embedding is not None else None,
                "embedding_model": embedding_model,
            }
            for memory, embedding, embedding_model in writes
        ]
        await session.execute(
            text("""
                /* memory_embedding_batch */
                WITH payload AS (
                    SELECT memory_id, embedding, embedding_model
                    FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS item(
                        memory_id text,
                        embedding text,
                        embedding_model text
                    )
                )
                UPDATE memories AS memory
                SET content_embedding = CASE
                    WHEN payload.embedding IS NULL THEN NULL
                    ELSE CAST(payload.embedding AS vector)
                END,
                    content_embedding_model = payload.embedding_model
                FROM payload
                WHERE memory.id = CAST(payload.memory_id AS uuid)
                  AND memory.owner_user_id = :owner_user_id
                """),
            {"owner_user_id": owner_user_id, "payload": json.dumps(payload)},
        )
        # The vector uses a raw pgvector cast, so SQLAlchemy does not synchronize
        # the ORM row automatically. Keep returned MemoryData aligned with the
        # value committed by the statement above (sessions do not expire on
        # commit).
        for memory, _embedding, embedding_model in writes:
            set_committed_value(memory, "content_embedding_model", embedding_model)

    @staticmethod
    async def _lock_core_memory_budget(
        session: AsyncSession,
        owner_user_id: str,
        scope_partition_key: str | None,
    ) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"memory-core-budget:{owner_user_id}:{scope_partition_key or ''}"},
        )

    @staticmethod
    async def _lock_archival_scopes(
        session: AsyncSession,
        owner_user_id: str,
        scopes: Sequence[CoreScopeKey],
        scope_partition_key: str | None,
    ) -> None:
        for scope, agent_id in sorted(set(scopes), key=lambda item: (item[0], item[1] or "")):
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {
                    "lock_key": (
                        f"memory-archival-dedup:{owner_user_id}:{scope_partition_key or ''}:{scope}:{agent_id or ''}"
                    )
                },
            )

    @staticmethod
    async def _core_scope_rows(
        session: AsyncSession,
        owner_user_id: str,
        scope_keys: Collection[CoreScopeKey],
        *,
        scope_partition_key: str | None,
    ) -> dict[CoreScopeKey, list[tuple[str, str]]]:
        """``(id, content)`` of every core row in each scope, in one query; callers hold the core budget lock."""
        rows: dict[CoreScopeKey, list[tuple[str, str]]] = {key: [] for key in scope_keys}
        if not scope_keys:
            return rows
        result = await session.execute(
            select(Memory.id, Memory.scope, Memory.agent_id, Memory.content).where(
                Memory.owner_user_id == owner_user_id,
                Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                Memory.kind == "core",
                or_(*(_scope_filter(scope, agent_id) for scope, agent_id in scope_keys)),
            )
        )
        for memory_id, scope, agent_id, content in result.all():
            rows[(scope, agent_id)].append((str(memory_id), content))
        return rows

    @staticmethod
    async def _find_memory_duplicates(
        session: AsyncSession,
        owner_user_id: str,
        candidates: Sequence[MemoryDuplicateKey],
        *,
        scope_partition_key: str | None,
        excluded_ids: Collection[str] = (),
    ) -> dict[MemoryDuplicateKey, Memory]:
        """Lock and return the rows that exactly match each candidate key.

        An archival row matches only while unexpired, with the same expiry and the same embedding model, so a
        repeated fact never borrows another lifetime or a vector from a different model.
        """
        if not candidates:
            return {}
        now = utc_now_aware()
        predicates = []
        for scope, agent_id, kind, content, valid_until, embedding_model in candidates:
            conditions = [_scope_filter(scope, agent_id), Memory.kind == kind, Memory.content == content]
            if kind == "archival":
                conditions.extend(
                    [
                        Memory.valid_until.is_not_distinct_from(valid_until),
                        or_(Memory.valid_until.is_(None), Memory.valid_until > now),
                        Memory.content_embedding.is_not(None),
                        Memory.content_embedding_model == embedding_model,
                    ]
                )
            predicates.append(and_(*conditions))
        stmt = (
            select(Memory)
            .prefix_with("/* memory_duplicate_preload */")
            .where(
                Memory.owner_user_id == owner_user_id,
                Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                or_(*predicates),
            )
            .order_by(Memory.id)
            .with_for_update()
        )
        if excluded_ids:
            stmt = stmt.where(Memory.id.not_in([uuid.UUID(memory_id) for memory_id in excluded_ids]))
        result = await session.execute(stmt)
        duplicates: dict[MemoryDuplicateKey, Memory] = {}
        for row in result.scalars().all():
            key = _memory_duplicate_key(
                typing_cast(str, row.scope),
                row.agent_id,
                typing_cast(str, row.kind),
                typing_cast(str, row.content),
                row.valid_until,
                row.content_embedding_model,
            )
            duplicates.setdefault(key, row)
        return duplicates

    @staticmethod
    async def _shorthand_rejections(
        session: AsyncSession,
        owner_user_id: str,
        writes: Sequence[_ShorthandWrite],
        *,
        scope_partition_key: str | None,
        released_ids: Collection[str] = (),
    ) -> dict[int, str]:
        """Return the reason, by write index, for every write that breaks the shorthand row contract.

        A ``Shorthand:`` write is rejected when it is malformed, or when a term or the meaning it defines is already
        defined in its owner/scope/agent by a row that remains (``released_ids`` are rows the same write deletes) or
        by an earlier accepted write. A rejected write leaves its target row unchanged, and the check repeats until
        the accepted writes are consistent with that. Callers hold the core-memory advisory lock, so concurrent
        writers serialize on this check.
        """
        rejected: dict[int, str] = {}
        parsed_writes: list[tuple[_ShorthandWrite, ShorthandTerms]] = []
        for write in writes:
            try:
                parsed = shorthand_terms(write.content)
            except ShorthandMemoryError as e:
                rejected[write.index] = str(e)
                continue
            if parsed is not None:
                parsed_writes.append((write, parsed))
        if not parsed_writes:
            return rejected
        scope_keys = {(write.scope, write.agent_id) for write, _terms in parsed_writes}
        result = await session.execute(
            select(Memory.id, Memory.scope, Memory.agent_id, Memory.content).where(
                Memory.owner_user_id == owner_user_id,
                Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                Memory.content.startswith(SHORTHAND_MEMORY_PREFIX, autoescape=True),
                or_(*(_scope_filter(scope, agent_id) for scope, agent_id in scope_keys)),
            )
        )
        stored_rows: dict[str, tuple[str, str | None, str, ShorthandTerms]] = {}
        for memory_id, scope, agent_id, content in result.all():
            key = str(memory_id)
            if key in released_ids:
                continue
            parsed = shorthand_terms(content)
            if parsed is not None:
                stored_rows[key] = (scope, agent_id, content, parsed)

        while True:
            accepted = [(write, parsed) for write, parsed in parsed_writes if write.index not in rejected]
            rewritten_ids = {write.memory_id for write, _parsed in accepted if write.memory_id is not None}
            final_rows = {key: row for key, row in stored_rows.items() if key not in rewritten_ids}
            newly_rejected: dict[int, str] = {}
            for write, (terms, meaning) in accepted:
                conflict: str | None = None
                for other_key, (other_scope, other_agent_id, other_content, other_parsed) in final_rows.items():
                    if (other_scope, other_agent_id) != (write.scope, write.agent_id) or other_content == write.content:
                        continue
                    other_terms, other_meaning = other_parsed
                    shared = sorted(terms & other_terms)
                    if not shared and meaning != other_meaning:
                        continue
                    existing = (
                        f"as id={other_key}; pass memory_id to update it"
                        if not other_key.startswith("operation:")
                        else f"in {other_key.replace(':', ' ')} of this batch"
                    )
                    subject = f"shorthand for '{shared[0]}'" if shared else "a shorthand row with this meaning"
                    conflict = f"{subject} already exists {existing}"
                    break
                if conflict is not None:
                    newly_rejected[write.index] = conflict
                    continue
                final_key = write.memory_id if write.memory_id is not None else f"operation:{write.index}"
                final_rows[final_key] = (write.scope, write.agent_id, write.content, (terms, meaning))
            if not newly_rejected:
                return rejected
            rejected.update(newly_rejected)

    async def create_memory(
        self,
        owner_user_id: str,
        scope: str,
        agent_id: str | None,
        kind: str,
        content: str,
        *,
        content_embedding: list[float] | None = None,
        content_embedding_model: str | None = None,
        source_conversation_id: str | None = None,
        valid_until: datetime | None = None,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> MemoryCreateResult:
        """Create a memory row, or resolve to the exact duplicate it repeats."""
        try:
            async with write_scope(self, session) as session:
                is_shorthand = content.startswith(SHORTHAND_MEMORY_PREFIX)
                if kind == "core" or is_shorthand:
                    await self._lock_core_memory_budget(session, owner_user_id, scope_partition_key)
                if kind == "archival":
                    await self._lock_archival_scopes(session, owner_user_id, [(scope, agent_id)], scope_partition_key)
                now = utc_now_aware()
                key = _memory_duplicate_key(scope, agent_id, kind, content, valid_until, content_embedding_model)
                duplicate = (
                    await self._find_memory_duplicates(
                        session,
                        owner_user_id,
                        [key],
                        scope_partition_key=scope_partition_key,
                    )
                ).get(key)
                if duplicate is not None:
                    # A repeated core fact refreshes recency and provenance; a repeated archival fact keeps the
                    # source and lifetime it was first saved with.
                    if kind == "core":
                        duplicate.updated_at = now
                        if source_conversation_id is not None:
                            duplicate.source_conversation_id = source_conversation_id
                    return MemoryCreateResult(memory=_memory_to_data(duplicate), outcome="unchanged_duplicate")
                if kind == "core":
                    scope_rows = await self._core_scope_rows(
                        session, owner_user_id, [(scope, agent_id)], scope_partition_key=scope_partition_key
                    )
                    before = [row_content for _id, row_content in scope_rows[(scope, agent_id)]]
                    _check_core_scope_growth(scope, before=before, after=[*before, content])
                if is_shorthand:
                    rejections = await self._shorthand_rejections(
                        session,
                        owner_user_id,
                        [_ShorthandWrite(index=0, memory_id=None, scope=scope, agent_id=agent_id, content=content)],
                        scope_partition_key=scope_partition_key,
                    )
                    if rejections:
                        raise ShorthandMemoryError(rejections[0])
                row = Memory(
                    owner_user_id=owner_user_id,
                    scope=scope,
                    agent_id=agent_id,
                    kind=kind,
                    content=content,
                    source_conversation_id=source_conversation_id,
                    scope_partition_key=scope_partition_key,
                    valid_until=valid_until,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                if content_embedding is not None:
                    await session.flush()
                    await self._write_memory_embeddings(
                        session,
                        owner_user_id,
                        [(row, content_embedding, content_embedding_model)],
                    )
                # The scope commits on exit; flush now so the server-generated id is loaded before the row is read.
                await session.flush()
                return MemoryCreateResult(memory=_memory_to_data(row), outcome="created")
        except SQLAlchemyError as e:
            _log_memory_db_error("create", e)
            raise

    async def update_memory(
        self,
        owner_user_id: str,
        memory_id: str,
        *,
        content: str | None = None,
        kind: str | None = None,
        content_embedding: list[float] | None = None,
        content_embedding_model: str | None = None,
        source_conversation_id: str | None = None,
        clear_source_on_content_change: bool = False,
        valid_until: datetime | None = None,
        set_valid_until: bool = False,
        scope_partition_key: str | None = None,
        expected_updated_at: datetime | None = None,
        requesting_agent_id: str | None = None,
        enforce_agent_scope: bool = False,
        session: AsyncSession | None = None,
    ) -> MemoryData | None:
        """Update a memory by id, rewriting its ``content_embedding`` when content or kind changes."""
        try:
            async with write_scope(self, session) as session:
                memory_uuid = uuid.UUID(memory_id)
                probe = (
                    await session.execute(
                        select(Memory.kind, Memory.scope, Memory.agent_id).where(
                            Memory.owner_user_id == owner_user_id,
                            Memory.id == memory_uuid,
                        )
                    )
                ).one_or_none()
                if probe is None:
                    return None
                row_kind, row_scope, row_agent_id = probe
                # Exact-duplicate lookups and every archival mutation for the
                # same scope share this lock.
                await self._lock_archival_scopes(
                    session, owner_user_id, [(row_scope, row_agent_id)], scope_partition_key
                )
                rewrites_shorthand = content is not None and content.startswith(SHORTHAND_MEMORY_PREFIX)
                if row_kind == "core" or kind == "core" or rewrites_shorthand:
                    await self._lock_core_memory_budget(session, owner_user_id, scope_partition_key)
                stmt = (
                    select(Memory)
                    .where(
                        Memory.owner_user_id == owner_user_id,
                        Memory.id == memory_uuid,
                        Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                    )
                    .with_for_update()
                )
                row = (await session.execute(stmt)).scalar_one_or_none()
                if not row:
                    return None

                if (
                    enforce_agent_scope
                    and typing_cast(str, row.scope) == "agent"
                    and typing_cast(str | None, row.agent_id) != requesting_agent_id
                ):
                    return None
                if expected_updated_at is not None and typing_cast(datetime, row.updated_at) != expected_updated_at:
                    raise MemoryContentConflict("Memory changed. Recall it again before retrying.")

                now = utc_now_aware()
                final_kind = kind if kind is not None else typing_cast(str, row.kind)
                if final_kind == "core":
                    final_content = content if content is not None else typing_cast(str, row.content)
                    scope_key: CoreScopeKey = (typing_cast(str, row.scope), typing_cast(str | None, row.agent_id))
                    key = _memory_duplicate_key(scope_key[0], scope_key[1], "core", final_content, None, None)
                    duplicate = (
                        await self._find_memory_duplicates(
                            session,
                            owner_user_id,
                            [key],
                            scope_partition_key=scope_partition_key,
                            excluded_ids=[str(row.id)],
                        )
                    ).get(key)
                    if duplicate is not None:
                        raise ValueError(
                            f"core memory {duplicate.id} already says this; forget this memory instead of "
                            "rewriting it as a duplicate"
                        )
                    scope_rows = (
                        await self._core_scope_rows(
                            session, owner_user_id, [scope_key], scope_partition_key=scope_partition_key
                        )
                    )[scope_key]
                    others = [row_content for other_id, row_content in scope_rows if other_id != str(row.id)]
                    _check_core_scope_growth(
                        scope_key[0],
                        before=[row_content for _id, row_content in scope_rows],
                        after=[*others, final_content],
                    )
                if rewrites_shorthand:
                    rejections = await self._shorthand_rejections(
                        session,
                        owner_user_id,
                        [
                            _ShorthandWrite(
                                index=0,
                                memory_id=str(row.id),
                                scope=typing_cast(str, row.scope),
                                agent_id=row.agent_id,
                                content=typing_cast(str, content),
                            )
                        ],
                        scope_partition_key=scope_partition_key,
                    )
                    if rejections:
                        raise ShorthandMemoryError(rejections[0])

                content_changed = content is not None and content != row.content
                if content is not None:
                    row.content = content
                if kind is not None:
                    row.kind = kind
                if source_conversation_id is not None or (clear_source_on_content_change and content_changed):
                    row.source_conversation_id = source_conversation_id
                if set_valid_until:
                    row.valid_until = valid_until
                row.updated_at = now
                await session.flush()
                if content is not None or kind is not None:
                    await self._write_memory_embeddings(
                        session,
                        owner_user_id,
                        [(row, content_embedding, content_embedding_model)],
                    )
                return _memory_to_data(row)
        except SQLAlchemyError as e:
            _log_memory_db_error("update", e)
            raise

    @staticmethod
    def _listed_memories_filter(
        owner_user_id: str,
        *,
        scope: str | None,
        agent_id: str | None,
        kind: str | None,
        scope_partition_key: str | None,
    ) -> list[Any]:
        conditions: list[Any] = [
            Memory.owner_user_id == owner_user_id,
            Memory.scope_partition_key.is_(None)
            if scope_partition_key is None
            else Memory.scope_partition_key == scope_partition_key,
        ]
        if scope is not None:
            conditions.append(Memory.scope == scope)
        if agent_id is not None:
            conditions.append(Memory.agent_id == agent_id)
        if kind is not None:
            conditions.append(Memory.kind == kind)
        return conditions

    async def list_prompt_core_memories(
        self,
        owner_user_id: str,
        *,
        agent_id: str | None,
        include_user_core: bool,
        include_agent_core: bool,
        scope_partition_key: str | None = None,
    ) -> list[MemoryData]:
        """Read the exact two prompt scopes with one fresh query and checkout."""
        scopes = []
        if include_user_core:
            scopes.append(Memory.scope == "user")
        if include_agent_core and agent_id:
            scopes.append(and_(Memory.scope == "agent", Memory.agent_id == agent_id))
        if not scopes:
            return []
        async with session_scope(self, None) as session:
            result = await session.execute(
                select(Memory)
                .where(
                    Memory.owner_user_id == owner_user_id,
                    Memory.kind == "core",
                    or_(Memory.valid_until.is_(None), Memory.valid_until > utc_now_aware()),
                    Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                    or_(*scopes),
                )
                .order_by(
                    case((Memory.scope == "user", 0), else_=1),
                    desc(Memory.updated_at),
                    desc(Memory.id),
                )
            )
            return [_memory_to_data(row) for row in result.scalars().all()]

    async def list_memories(
        self,
        owner_user_id: str,
        *,
        scope: str | None = None,
        agent_id: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
        after: MemoryListPosition | None = None,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[MemoryData]:
        """List a user's memories, expired archival rows included, optionally filtered by scope/kind."""
        try:
            async with session_scope(self, session) as scoped:
                kind_rank = literal_column("CASE WHEN kind = 'core' THEN 1 ELSE 0 END")
                scope_rank = literal_column("CASE WHEN scope = 'user' THEN 1 ELSE 0 END")
                stmt = (
                    select(Memory)
                    .where(
                        *self._listed_memories_filter(
                            owner_user_id,
                            scope=scope,
                            agent_id=agent_id,
                            kind=kind,
                            scope_partition_key=scope_partition_key,
                        )
                    )
                    .order_by(
                        desc(kind_rank),
                        desc(scope_rank),
                        desc(Memory.updated_at),
                        desc(Memory.id),
                    )
                )
                if after is not None:
                    stmt = stmt.where(
                        tuple_(kind_rank, scope_rank, Memory.updated_at, Memory.id)
                        < tuple_(
                            1 if after.kind == "core" else 0,
                            1 if after.scope == "user" else 0,
                            after.updated_at,
                            uuid.UUID(after.id),
                        )
                    )
                if limit is not None:
                    stmt = stmt.limit(limit)
                result = await scoped.execute(stmt)
                return [_memory_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            _log_memory_db_error("list", e)
            raise

    async def count_memories(
        self,
        owner_user_id: str,
        *,
        scope: str | None = None,
        agent_id: str | None = None,
        kind: str | None = None,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """Count a user's memories, expired archival rows included, optionally filtered by scope/kind."""
        try:
            async with session_scope(self, session) as scoped:
                stmt = (
                    select(func.count())
                    .select_from(Memory)
                    .where(
                        *self._listed_memories_filter(
                            owner_user_id,
                            scope=scope,
                            agent_id=agent_id,
                            kind=kind,
                            scope_partition_key=scope_partition_key,
                        )
                    )
                )
                return (await scoped.execute(stmt)).scalar_one()
        except SQLAlchemyError as e:
            _log_memory_db_error("count", e)
            raise

    async def delete_memory(
        self,
        owner_user_id: str,
        memory_id: str,
        *,
        requesting_agent_id: str | None = None,
        enforce_agent_scope: bool = False,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> MemoryData | None:
        """Delete a memory row and its embedding; return the row as it was, or None when none matched."""
        try:
            async with write_scope(self, session) as session:
                access_filters = [
                    Memory.owner_user_id == owner_user_id,
                    Memory.id == uuid.UUID(memory_id),
                    Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                ]
                if enforce_agent_scope:
                    access_filters.append(
                        or_(
                            Memory.scope == "user",
                            and_(Memory.scope == "agent", Memory.agent_id == requesting_agent_id),
                        )
                    )
                probe = (
                    await session.execute(select(Memory.scope, Memory.agent_id).where(*access_filters))
                ).one_or_none()
                if probe is None:
                    return None
                await self._lock_archival_scopes(session, owner_user_id, [probe], scope_partition_key)
                row = (
                    await session.execute(select(Memory).where(*access_filters).with_for_update())
                ).scalar_one_or_none()
                if not row:
                    return None
                deleted = _memory_to_data(row)
                await session.delete(row)
                return deleted
        except SQLAlchemyError as e:
            _log_memory_db_error("delete", e)
            raise

    async def apply_memory_operations(
        self,
        owner_user_id: str,
        operations: Sequence[MemoryMutationData],
        *,
        scope_partition_key: str | None = None,
        on_applied: Callable[[AsyncSession], Awaitable[None]] | None = None,
        session: AsyncSession | None = None,
    ) -> MemoryBatchResult:
        """Apply memory row mutations in one transaction; an add reuses only an exact duplicate.

        Every write that breaks the shorthand row contract is left out and reported in ``rejected``; the rest apply
        with the embeddings the caller computed. When every operation is left out, nothing is written and
        ``ShorthandMemoryError`` is raised. ``on_applied`` runs inside the transaction after the rows are written.
        """
        try:
            async with write_scope(self, session) as session:
                await self._lock_memory_write_scopes(session, owner_user_id, operations, scope_partition_key)
                target_ids, existing_by_id = await self._lock_memory_targets(
                    session, owner_user_id, operations, scope_partition_key
                )

                rejections = await self._shorthand_rejections(
                    session,
                    owner_user_id,
                    [
                        _ShorthandWrite(
                            index=index,
                            memory_id=operation.id,
                            scope=operation.scope,
                            agent_id=operation.agent_id,
                            content=operation.content,
                        )
                        for index, operation in enumerate(operations)
                        if operation.content is not None
                    ],
                    scope_partition_key=scope_partition_key,
                    released_ids=[operation.id for operation in operations if operation.action == "delete"],
                )
                if len(rejections) == len(operations):
                    raise ShorthandMemoryError("; ".join(rejections[index] for index in sorted(rejections)))
                accepted = [operation for index, operation in enumerate(operations) if index not in rejections]

                core_scope_keys, add_keys, core_updates = _plan_core_memory_checks(accepted, existing_by_id)
                duplicates = await self._find_memory_duplicates(
                    session,
                    owner_user_id,
                    [*add_keys, *core_updates],
                    scope_partition_key=scope_partition_key,
                    excluded_ids=target_ids,
                )
                core_rows_before = await self._core_scope_rows(
                    session,
                    owner_user_id,
                    core_scope_keys,
                    scope_partition_key=scope_partition_key,
                )

                result_rows, new_rows, embedding_writes = await self._apply_accepted_memory_operations(
                    session,
                    owner_user_id,
                    accepted,
                    existing_by_id=existing_by_id,
                    duplicates=duplicates,
                    scope_partition_key=scope_partition_key,
                )

                if new_rows:
                    await _insert_new_memories(session, new_rows)
                await session.flush()
                core_rows_after = await self._core_scope_rows(
                    session,
                    owner_user_id,
                    core_scope_keys,
                    scope_partition_key=scope_partition_key,
                )
                for scope, agent_id in core_scope_keys:
                    _check_core_scope_growth(
                        scope,
                        before=[content for _id, content in core_rows_before[(scope, agent_id)]],
                        after=[content for _id, content in core_rows_after[(scope, agent_id)]],
                    )
                await self._write_memory_embeddings(session, owner_user_id, embedding_writes)
                if on_applied is not None:
                    await on_applied(session)
                return MemoryBatchResult(
                    rows=[_memory_to_data(row) for row in result_rows],
                    rejected=[
                        RejectedMemoryOperation(operation_index=index, reason=rejections[index])
                        for index in sorted(rejections)
                    ],
                )
        except SQLAlchemyError as e:
            _log_memory_db_error("apply_operations", e)
            raise

    async def _lock_memory_write_scopes(
        self,
        session: AsyncSession,
        owner_user_id: str,
        operations: Sequence[MemoryMutationData],
        scope_partition_key: str | None,
    ) -> None:
        """Take the archival-scope and core-budget advisory locks the batch's writes need."""
        # Exact-duplicate lookups and every archival write in a scope take
        # the same advisory lock, so concurrent writers of one new fact
        # resolve to one row.
        archival_write_scopes = [
            (operation.scope, operation.agent_id)
            for operation in operations
            if operation.action in {"update", "delete"} or operation.kind == "archival"
        ]
        if archival_write_scopes:
            await self._lock_archival_scopes(session, owner_user_id, archival_write_scopes, scope_partition_key)
        if any(
            operation.kind == "core"
            or operation.action in {"update", "delete"}
            or (operation.content is not None and operation.content.startswith(SHORTHAND_MEMORY_PREFIX))
            for operation in operations
        ):
            await self._lock_core_memory_budget(session, owner_user_id, scope_partition_key)

    async def _lock_memory_targets(
        self,
        session: AsyncSession,
        owner_user_id: str,
        operations: Sequence[MemoryMutationData],
        scope_partition_key: str | None,
    ) -> tuple[list[str], dict[str, Memory]]:
        """Lock every targeted row in id order; refuse missing targets and rows changed since review."""
        target_ids = sorted({operation.id for operation in operations if operation.id is not None})
        existing_by_id: dict[str, Memory] = {}
        if target_ids:
            stmt = (
                select(Memory)
                .prefix_with("/* memory_target_lock */")
                .where(
                    Memory.owner_user_id == owner_user_id,
                    Memory.id.in_([uuid.UUID(target_id) for target_id in target_ids]),
                    Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                )
                # Deterministic lock-acquisition order: concurrent same-user
                # consolidations that touch overlapping rows would otherwise
                # take FOR UPDATE locks in arbitrary order and risk a
                # Postgres deadlock (which aborts the whole cycle).
                .order_by(Memory.id)
                .with_for_update()
            )
            result = await session.execute(stmt)
            existing_by_id = {str(row.id): row for row in result.scalars().all()}
            missing_ids = [target_id for target_id in target_ids if target_id not in existing_by_id]
            if missing_ids:
                raise ValueError(f"memory operation target not found: {', '.join(missing_ids)}")
            for operation in operations:
                if operation.id is not None and (
                    typing_cast(datetime, existing_by_id[operation.id].updated_at) != operation.expected_updated_at
                ):
                    raise MemoryContentConflict("Memory changed since review; review it again before retrying.")
        return target_ids, existing_by_id

    async def _apply_accepted_memory_operations(
        self,
        session: AsyncSession,
        owner_user_id: str,
        accepted: list[MemoryMutationData],
        *,
        existing_by_id: dict[str, Memory],
        duplicates: dict[MemoryDuplicateKey, Memory],
        scope_partition_key: str | None,
    ) -> tuple[list[Memory], dict[MemoryDuplicateKey, Memory], list[tuple[Memory, list[float] | None, str | None]]]:
        """Stage adds (reusing exact duplicates), updates and deletes; return rows, new rows and embedding writes."""
        now = utc_now_aware()
        result_rows: list[Memory] = []
        # Rows this batch inserts, so an exact duplicate later in the batch shares one row.
        new_rows: dict[MemoryDuplicateKey, Memory] = {}
        # (row, final-state embedding) to write once ids exist after flush.
        # Adds only enqueue when they carry a vector (archival); updates
        # always enqueue so the stored vector tracks the new state
        # (set for archival, cleared for core / archival→core).
        embedding_writes: list[tuple[Memory, list[float] | None, str | None]] = []
        for operation in accepted:
            if operation.action == "add":
                kind = typing_cast(str, operation.kind)
                content = typing_cast(str, operation.content)
                key = _memory_duplicate_key(
                    operation.scope,
                    operation.agent_id,
                    kind,
                    content,
                    operation.valid_until,
                    operation.content_embedding_model,
                )
                duplicate = duplicates.get(key) or new_rows.get(key)
                if duplicate is not None:
                    if kind == "core":
                        duplicate.updated_at = now
                        if operation.source_conversation_id is not None:
                            duplicate.source_conversation_id = operation.source_conversation_id
                    result_rows.append(duplicate)
                    continue
                row = Memory(
                    id=uuid.uuid4(),
                    owner_user_id=owner_user_id,
                    scope=operation.scope,
                    agent_id=operation.agent_id,
                    kind=kind,
                    content=content,
                    source_conversation_id=operation.source_conversation_id,
                    scope_partition_key=scope_partition_key,
                    valid_until=operation.valid_until,
                    created_at=now,
                    updated_at=now,
                )
                result_rows.append(row)
                new_rows[key] = row
                if operation.content_embedding is not None:
                    embedding_writes.append((row, operation.content_embedding, operation.content_embedding_model))
                continue
            row = existing_by_id[typing_cast(str, operation.id)]
            if operation.action == "delete":
                await session.delete(row)
                continue
            final_kind = operation.kind if operation.kind is not None else typing_cast(str, row.kind)
            if final_kind == "core":
                final_content = operation.content if operation.content is not None else row.content
                duplicate = duplicates.get(
                    _memory_duplicate_key(operation.scope, operation.agent_id, "core", final_content, None, None)
                )
                if duplicate is not None:
                    await session.delete(duplicate)
            if operation.content is not None:
                row.content = operation.content
            if operation.kind is not None:
                row.kind = operation.kind
            if operation.source_conversation_id is not None:
                row.source_conversation_id = operation.source_conversation_id
            if operation.set_valid_until:
                row.valid_until = operation.valid_until
            row.updated_at = now
            result_rows.append(row)
            if operation.content is not None or operation.kind is not None:
                embedding_writes.append((row, operation.content_embedding, operation.content_embedding_model))
        return result_rows, new_rows, embedding_writes

    async def has_recallable_archival_memories(
        self,
        user_id: str,
        *,
        agent_id: str | None = None,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        """Whether ``user_id`` has an unexpired archival memory in the user scope or ``agent_id``'s agent scope."""
        try:
            async with session_scope(self, session) as scoped:
                user_scope = Memory.scope == "user"
                if agent_id is not None:
                    scope_filter = or_(user_scope, and_(Memory.scope == "agent", Memory.agent_id == agent_id))
                else:
                    scope_filter = user_scope
                presence_stmt = (
                    select(Memory.id)
                    .where(
                        Memory.owner_user_id == user_id,
                        Memory.kind == "archival",
                        Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                        or_(Memory.valid_until.is_(None), Memory.valid_until > utc_now_aware()),
                        scope_filter,
                    )
                    .limit(1)
                )
                return (await scoped.execute(presence_stmt)).first() is not None
        except SQLAlchemyError as e:
            _log_memory_db_error("recall_presence", e)
            raise

    async def recall_archival_memories(
        self,
        user_id: str,
        query: str,
        *,
        agent_id: str | None = None,
        limit: int,
        min_score: float,
        query_embedding: list[float] | None,
        query_embedding_model: str | None,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> ArchivalRecall:
        """Rank unexpired archival memories for ``user_id``.

        A non-empty ``query`` takes its embedding and exact model: the semantic (cosine, ``min_score``-floored) and
        keyword (FTS) branches are fused via RRF (``search="hybrid"``). An empty/whitespace query takes neither and
        returns the keyword "view all" ordering (``search="list"``). ``limit`` must be positive; callers own their
        public caps at the API/tool boundary.
        """
        if limit <= 0:
            raise ValueError(f"recall_archival_memories: limit must be a positive integer, got {limit}")
        search_text = query.strip()
        if (query_embedding is None) != (query_embedding_model is None) or bool(search_text) != (
            query_embedding is not None
        ):
            raise ValueError("a non-empty recall query takes its embedding and model; an empty query takes neither")
        # Each branch fetches a wider candidate pool than ``limit`` so fusion can
        # rerank across them before truncating (mirrors KB hybrid search).
        candidate_limit = limit * 4 if search_text else limit
        try:
            async with session_scope(self, session) as scoped:
                # Keyword branch always runs: it owns the empty-query ordering
                # and supplies the lexical side of fusion. No ``min_score`` floor
                # here — the floor lives on the semantic branch.
                keyword_result = await scoped.execute(
                    text(ARCHIVAL_RECALL_SQL),
                    {
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "query": search_text,
                        "scope_partition_key": scope_partition_key,
                        "limit": candidate_limit,
                    },
                )
                keyword_matches = [_recall_match(row) for row in keyword_result.mappings().all()]
                if query_embedding is None:
                    return ArchivalRecall(matches=keyword_matches, search="list")

                vector_result = await scoped.execute(
                    text(ARCHIVAL_VECTOR_SQL),
                    {
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "query_embedding": vector_literal(query_embedding),
                        "embedding_model": query_embedding_model,
                        "scope_partition_key": scope_partition_key,
                        "min_score": min_score,
                        "limit": candidate_limit,
                    },
                )
                semantic_matches = [_recall_match(row) for row in vector_result.mappings().all()]
                return ArchivalRecall(
                    matches=fuse_archival_matches(semantic_matches, keyword_matches, limit=limit),
                    search="hybrid",
                )
        except SQLAlchemyError as e:
            _log_memory_db_error("recall", e)
            raise

    async def list_recallable_memories(
        self,
        user_id: str,
        *,
        agent_id: str | None,
        limit: int,
        after: tuple[datetime, str] | None = None,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> MemoryListingPage:
        """Page active user/agent memories by updated_at DESC, id DESC, strictly after the ``after`` position."""
        if limit <= 0:
            raise ValueError("memory listing requires a positive limit")
        parameters: dict[str, object] = {
            "user_id": user_id,
            "agent_id": agent_id,
            "scope_partition_key": scope_partition_key,
            "limit": limit + 1,
        }
        seek = ""
        if after is not None:
            seek = "AND (updated_at, id) < (:after_updated_at, CAST(:after_id AS uuid))"
            parameters["after_updated_at"], parameters["after_id"] = after
        async with session_scope(self, session) as scoped:
            result = await scoped.execute(
                text(f"""
                    SELECT id::text AS id, scope, agent_id, kind, content, source_conversation_id,
                           valid_until, updated_at, 1.0 AS score
                    FROM memories
                    WHERE {_recall_scope_filter()} {seek}
                    ORDER BY updated_at DESC, id DESC
                    LIMIT :limit
                """),  # noqa: S608  # QRY-5[sql-builder]: _recall_scope_filter() and seek are fixed SQL; values are bind params
                parameters,
            )
            rows = list(result.mappings().all())
            matches = [_recall_match(row) for row in rows]
            stored = bool(matches)
            if not matches and after is not None:
                stored = (
                    await scoped.execute(
                        text(f"SELECT EXISTS (SELECT 1 FROM memories WHERE {_recall_scope_filter()})"),  # noqa: S608  # QRY-5[sql-builder]: fixed SQL from _recall_scope_filter()
                        parameters,
                    )
                ).scalar_one()
        last = rows[limit - 1] if len(rows) > limit else None
        return MemoryListingPage(
            matches=matches[:limit],
            next_after=(last["updated_at"], last["id"]) if last is not None else None,
            stored=stored,
        )

    async def recall_core_memories(
        self,
        user_id: str,
        query: str,
        *,
        agent_id: str | None = None,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> CoreRecall:
        """Keyword-match core memories in the user scope plus ``agent_id``'s agent scope.

        Core rows carry no embeddings, so matching is FTS only. An empty/whitespace query returns every core memory.
        """
        try:
            async with session_scope(self, session) as scoped:
                result = await scoped.execute(
                    text(CORE_RECALL_SQL),
                    {
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "query": query.strip(),
                        "scope_partition_key": scope_partition_key,
                    },
                )
                rows = result.mappings().all()
        except SQLAlchemyError as e:
            _log_memory_db_error("recall_core", e)
            raise
        return CoreRecall(matches=[_recall_match(row) for row in rows if row["matched"]], stored=bool(rows))

    async def select_archival_candidates(
        self,
        user_id: str,
        *,
        scope: str,
        agent_id: str | None,
        query_embedding: list[float],
        query_embedding_model: str,
        limit: int,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[MemoryData]:
        """Return the ``limit`` unexpired archival rows in one scope nearest ``query_embedding``."""
        if limit <= 0:
            raise ValueError(f"select_archival_candidates: limit must be a positive integer, got {limit}")
        try:
            async with session_scope(self, session) as scoped:
                result = await scoped.execute(
                    text(ARCHIVAL_SCOPE_CANDIDATES_SQL),
                    {
                        "user_id": user_id,
                        "scope": scope,
                        "agent_id": agent_id,
                        "query_embedding": vector_literal(query_embedding),
                        "embedding_model": query_embedding_model,
                        "scope_partition_key": scope_partition_key,
                        "limit": limit,
                    },
                )
                return [MemoryData.model_validate(dict(row)) for row in result.mappings().all()]
        except SQLAlchemyError as e:
            _log_memory_db_error("select_archival_candidates", e)
            raise

    async def has_archival_memories_to_embed(
        self, embedding_model: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Whether any archival row, across every owner, has a missing vector or one from another model."""
        try:
            async with session_scope(self, session) as scoped:
                result = await scoped.execute(
                    text(f"SELECT EXISTS (SELECT 1 FROM memories WHERE {_ARCHIVAL_NEEDS_EMBEDDING_SQL})"),  # noqa: S608  # QRY-5[module-constant]: _ARCHIVAL_NEEDS_EMBEDDING_SQL module constant
                    {"embedding_model": embedding_model},
                )
                return result.scalar_one()
        except SQLAlchemyError as e:
            _log_memory_db_error("archival_to_embed_presence", e)
            raise

    async def list_archival_memories_to_embed(
        self,
        embedding_model: str,
        *,
        after_id: str | None,
        session: AsyncSession | None = None,
    ) -> list[tuple[str, str]]:
        """``(id, content)`` of the next page of archival rows to embed with ``embedding_model``, in id order."""
        try:
            async with session_scope(self, session) as scoped:
                result = await scoped.execute(
                    text(
                        f"""
                        SELECT id::text AS id, content
                        FROM memories
                        WHERE {_ARCHIVAL_NEEDS_EMBEDDING_SQL}
                          AND (CAST(:after_id AS text) IS NULL OR id > CAST(:after_id AS uuid))
                        ORDER BY id
                        LIMIT :limit
                        """  # noqa: S608  # QRY-5[module-constant]: _ARCHIVAL_NEEDS_EMBEDDING_SQL module constant
                    ),
                    {"embedding_model": embedding_model, "after_id": after_id, "limit": ARCHIVAL_REEMBED_PAGE_SIZE},
                )
                return [(row.id, row.content) for row in result]
        except SQLAlchemyError as e:
            _log_memory_db_error("list_archival_to_embed", e)
            raise

    async def store_archival_memory_embeddings(
        self,
        embeddings: Sequence[tuple[str, str, list[float]]],
        *,
        embedding_model: str,
        session: AsyncSession | None = None,
    ) -> int:
        """Write ``(id, embedded_content, vector)`` for rows still archival with exactly that content.

        A row edited, converted to core, deleted, or already embedded with ``embedding_model`` since it was read is
        left alone. The tenant's selected model is locked until commit, so an old worker cannot overwrite vectors
        after a model change. Raises ``MemoryEmbeddingModelChanged`` for superseded batches. Returns rows written.
        """
        if not embeddings:
            return 0
        payload = [
            {"memory_id": memory_id, "embedded_content": content, "embedding": vector_literal(vector)}
            for memory_id, content, vector in embeddings
        ]
        try:
            async with write_scope(self, session) as session:
                # Model changes take FOR UPDATE on this singleton before queuing replacement work. Take the
                # compatible read lock first: no provider request runs while holding it, only this bulk write.
                selected_models = (
                    await session.execute(text("SELECT llm_enabled_embedding_models FROM tenant_config FOR SHARE"))
                ).scalar_one()
                if selected_models != [embedding_model]:
                    raise MemoryEmbeddingModelChanged("The tenant memory embedding model changed")
                result = await session.execute(
                    text(
                        f"""
                        WITH payload AS (
                            SELECT memory_id, embedded_content, embedding
                            FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS item(
                                memory_id text,
                                embedded_content text,
                                embedding text
                            )
                        )
                        UPDATE memories
                        SET content_embedding = CAST(payload.embedding AS vector),
                            content_embedding_model = :embedding_model
                        FROM payload
                        WHERE memories.id = CAST(payload.memory_id AS uuid)
                          AND memories.content = payload.embedded_content
                          AND {_ARCHIVAL_NEEDS_EMBEDDING_SQL}
                        RETURNING memories.id
                        """  # noqa: S608  # QRY-5[module-constant]: _ARCHIVAL_NEEDS_EMBEDDING_SQL module constant
                    ),
                    {"payload": json.dumps(payload), "embedding_model": embedding_model},
                )
                written = len(result.all())
                return written
        except SQLAlchemyError as e:
            _log_memory_db_error("store_archival_embeddings", e)
            raise


def _plan_core_memory_checks(
    accepted: list[MemoryMutationData], existing_by_id: dict[str, Memory]
) -> tuple[set[CoreScopeKey], list[MemoryDuplicateKey], list[MemoryDuplicateKey]]:
    """Collect core scopes to re-check, add keys and core update keys; refuse updates that collide."""
    core_scope_keys: set[CoreScopeKey] = set()
    add_keys: list[MemoryDuplicateKey] = []
    core_updates: list[MemoryDuplicateKey] = []
    for operation in accepted:
        if operation.action == "add":
            add_keys.append(
                _memory_duplicate_key(
                    operation.scope,
                    operation.agent_id,
                    typing_cast(str, operation.kind),
                    typing_cast(str, operation.content),
                    operation.valid_until,
                    operation.content_embedding_model,
                )
            )
            if operation.kind == "core":
                core_scope_keys.add((operation.scope, operation.agent_id))
            continue
        existing = existing_by_id[typing_cast(str, operation.id)]
        existing_kind = typing_cast(str, existing.kind)
        if existing_kind == "core" or operation.kind == "core":
            core_scope_keys.add((operation.scope, operation.agent_id))
        if operation.action == "update" and (operation.kind or existing_kind) == "core":
            core_updates.append(
                _memory_duplicate_key(
                    operation.scope,
                    operation.agent_id,
                    "core",
                    operation.content if operation.content is not None else existing.content,
                    None,
                    None,
                )
            )
    if len(core_updates) != len(set(core_updates)):
        raise ValueError("multiple core updates would produce identical memory rows")
    if set(add_keys).intersection(core_updates):
        raise ValueError("core add and update would produce identical memory rows")
    return core_scope_keys, add_keys, core_updates


async def _insert_new_memories(session: AsyncSession, new_rows: dict[MemoryDuplicateKey, Memory]) -> None:
    """Insert every new row in one statement, however many adds the batch carries."""
    await session.execute(
        pg_insert(Memory).values(
            [
                {
                    "id": row.id,
                    "owner_user_id": row.owner_user_id,
                    "scope": row.scope,
                    "agent_id": row.agent_id,
                    "kind": row.kind,
                    "content": row.content,
                    "source_conversation_id": row.source_conversation_id,
                    "scope_partition_key": row.scope_partition_key,
                    "valid_until": row.valid_until,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                }
                for row in new_rows.values()
            ]
        )
    )
