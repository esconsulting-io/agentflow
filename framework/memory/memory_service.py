"""User memory service."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from framework.database.base import MemoryData, MemoryDedupProbeData, MemoryMutationData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.memory.embedding import embed_memory_contents, embed_memory_query
from framework.memory.recall import ArchivalRecallMatch
from framework.prompts.block_registry import invalidate_user_prompt_block_cache
from framework.utils.datetime_utils import as_utc_naive

logger = get_logger()

MemoryKind = Literal["core", "archival"]
Scope = Literal["user", "agent"]

MEMORY_KINDS: frozenset[str] = frozenset({"core", "archival"})
MEMORY_SCOPES: frozenset[str] = frozenset({"user", "agent"})
MEMORY_CONTENT_LIMITS: dict[MemoryKind, int] = {"core": 4000, "archival": 4000}
MAX_MEMORY_CONTENT_CHARS = max(MEMORY_CONTENT_LIMITS.values())
MAX_MEMORY_QUERY_CHARS = 500
CORE_MEMORY_PROMPT_MAX_CHARS = 12000
MAX_MEMORY_OPERATIONS = 20

# Write-time archival dedup floor. An archival ``add`` whose embedding is at
# least this cosine-similar to an existing archival row in the SAME
# (owner, scope, agent) updates that row in place instead of inserting a
# near-duplicate. Set high and conservative: genuine restatements of one fact
# embed at ~0.92+, while distinct-but-related facts typically sit below ~0.9, so
# this collapses true duplicates without merging separate facts. This backstops
# the bounded sleep-time candidate set: the LLM sees only the nearest archival
# rows, so it can't dedup across the rows it never receives.
ARCHIVAL_DEDUP_COSINE_THRESHOLD = 0.92


@dataclass(kw_only=True)
class MemoryOperation:
    """One sleep-time memory operation."""

    action: Literal["add", "update", "delete"]
    id: str | None = None
    content: str | None = None
    kind: MemoryKind | None = None
    scope: Scope = "user"
    agent_id: str | None = None
    valid_until: datetime | None = None
    set_valid_until: bool = False

    def __post_init__(self) -> None:
        if self.action not in {"add", "update", "delete"}:
            raise ValueError(f"unknown memory operation action {self.action!r}")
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


async def _embed_archival_content(content: str, kind: MemoryKind) -> list[float] | None:
    """Embed archival content synchronously; ``core`` rows are never searched.

    Raises if embedding fails so the write fails loudly rather than persisting an
    archival row with a NULL vector that hybrid recall would silently miss.
    """
    if kind != "archival":
        return None
    return (await embed_memory_contents([content]))[0]


async def _dedup_archival_add_target(
    user_id: str,
    *,
    scope: Scope,
    agent_id: str | None,
    content_embedding: list[float],
    excluded_ids: frozenset[str] = frozenset(),
) -> str | None:
    """Return the id of a near-duplicate archival row to update in place, else None.

    Compares ``content_embedding`` against existing non-deleted archival rows in
    the SAME (owner, scope, agent) and returns the nearest row's id when its
    cosine similarity clears ``ARCHIVAL_DEDUP_COSINE_THRESHOLD``. ``excluded_ids``
    are rows already targeted by other operations in the same batch — never
    redirect onto them (avoids two writes to one row). DB errors propagate.

    Dedup is a best-effort backstop, not a uniqueness guarantee: the probe and
    the follow-up write are separate transactions, so between them
    (1) the redirect target can be DELETED (both callers fall back to a fresh
        insert rather than dropping the fact),
    (2) the target can be concurrently UPDATED — the redirect write then clobbers
        that update last-writer-wins; bounded because both contents are
        >= ARCHIVAL_DEDUP_COSINE_THRESHOLD (0.92) similar, and the next
        consolidation pass reconciles them, and
    (3) two concurrent near-identical adds can each MISS the other and skip the
        merge.
    The high threshold keeps any missed/clobbered pair near-identical, and the
    next consolidation pass re-merges it.
    """
    db = await get_database()
    nearest = await db.find_nearest_archival(user_id, scope=scope, agent_id=agent_id, query_embedding=content_embedding)
    if nearest is None:
        return None
    nearest_id, similarity = nearest
    if similarity >= ARCHIVAL_DEDUP_COSINE_THRESHOLD and nearest_id not in excluded_ids:
        # Emit on every redirect so dedup frequency and similarity are auditable
        # in production (the redirect otherwise rewrites an add into an update
        # with no other visible signal).
        logger.info(
            "archival add deduplicated onto existing row",
            event="memory_archival_dedup_redirect",
            data={
                "user_id": user_id,
                "scope": scope,
                "agent_id": agent_id,
                "target_id": nearest_id,
                "similarity": round(similarity, 4),
            },
        )
        return nearest_id
    return None


async def create_memory(
    user_id: str,
    content: str,
    kind: MemoryKind = "core",
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
    source_conversation_id: str | None = None,
    valid_until: datetime | None = None,
) -> MemoryData:
    """Create one memory row."""
    checked_kind = _validate_kind(kind)
    checked_scope = _validate_scope(scope, agent_id)
    _validate_content(content, checked_kind)
    stored_valid_until = as_utc_naive(valid_until) if valid_until is not None else None
    if checked_kind == "core" and stored_valid_until is not None:
        raise ValueError("valid_until is only supported for archival memory")
    content_embedding = await _embed_archival_content(content, checked_kind)
    db = await get_database()
    if checked_kind == "archival":
        assert content_embedding is not None
        target_id = await _dedup_archival_add_target(
            user_id, scope=checked_scope, agent_id=agent_id, content_embedding=content_embedding
        )
        if target_id is not None:
            # Near-duplicate of an existing row: replace it in place. ``None`` here
            # means it was deleted between the probe and the write — fall through
            # to a fresh insert rather than silently dropping the fact.
            updated = await db.update_memory(
                user_id,
                target_id,
                content=content,
                kind=checked_kind,
                content_embedding=content_embedding,
                source_conversation_id=source_conversation_id,
                valid_until=stored_valid_until,
                set_valid_until=True,
            )
            if updated is not None:
                _invalidate_memory_prompt_cache(user_id)
                return updated
    result = await db.create_memory(
        user_id,
        checked_scope,
        agent_id,
        checked_kind,
        content,
        content_embedding=content_embedding,
        source_conversation_id=source_conversation_id,
        valid_until=stored_valid_until,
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
) -> MemoryData | None:
    """Update one active memory row."""
    checked_memory_id = _validate_memory_id(memory_id)
    checked_kind = _validate_kind(kind) if kind is not None else None
    if content is None and checked_kind is None and not set_valid_until:
        raise ValueError("at least one of content, kind, or valid_until is required")
    stored_valid_until = as_utc_naive(valid_until) if valid_until is not None else None
    db = await get_database()
    needs_existing = content is None or checked_kind is None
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
    final_content = content if content is not None else existing.content  # type: ignore[union-attr]
    final_kind = checked_kind if checked_kind is not None else _validate_kind(existing.kind)  # type: ignore[union-attr]
    if final_kind == "core" and stored_valid_until is not None:
        raise ValueError("valid_until is only supported for archival memory")
    if final_kind == "core":
        stored_valid_until = None
        set_valid_until = True
    content_embedding = (
        await _embed_archival_content(final_content, final_kind)
        if content is not None or checked_kind is not None
        else None
    )
    result = await db.update_memory(
        user_id,
        checked_memory_id,
        content=content,
        kind=checked_kind,
        content_embedding=content_embedding,
        valid_until=stored_valid_until,
        set_valid_until=set_valid_until,
    )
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


async def select_archival_candidates(
    user_id: str,
    query_embedding: list[float],
    *,
    scope: Scope = "user",
    agent_id: str | None = None,
    limit: int,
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
        limit=limit,
    )


def format_memory_contents_with_rows(
    memories: list[MemoryData], *, max_chars: int | None = None
) -> tuple[str, list[MemoryData]]:
    """Render memory rows as a compact prompt list, returning the rows included.

    The included rows are the ones whose complete content appears in the
    rendered text. A partially rendered first row is a preview only and is not
    safe to use as a snapshot anchor.
    """
    lines: list[str] = []
    included: list[MemoryData] = []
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
) -> list[MemoryData]:
    """Validate and atomically apply one bounded sleep-time memory batch."""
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
    existing_rows = await db.get_memories(user_id, sorted(touched_ids)) if touched_ids else []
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
    if archival_contents:
        vectors = await embed_memory_contents(archival_contents)
        embeddings_by_index = dict(zip(archival_indices, vectors, strict=True))

    # Write-time dedup (G7): an archival ``add`` near-identical to an existing
    # archival row in its scope is rewritten as an update of that row, so the
    # bounded sleep-time candidate set can't grow silent duplicates. Probe in
    # operation order; reserve each chosen target (plus rows explicitly touched
    # above) so two adds never collapse onto the same EXISTING row. This does not
    # cover two near-identical NOVEL adds in one batch that match no existing row:
    # each probes clean, both insert, and the next consolidation pass re-merges
    # them.
    dedup_probes = [
        MemoryDedupProbeData(
            operation_index=index,
            scope=operations[index].scope,
            agent_id=operations[index].agent_id,
            query_embedding=embeddings_by_index[index],
        )
        for index in archival_indices
        if operations[index].action == "add"
    ]
    nearest_by_index = await db.find_nearest_archival_batch(user_id, dedup_probes) if dedup_probes else {}

    dedup_targets: dict[int, str] = {}
    reserved_ids = set(touched_ids)
    for index in (probe.operation_index for probe in dedup_probes):
        operation = operations[index]
        nearest = nearest_by_index.get(index)
        if nearest is None:
            continue
        target_id, similarity = nearest
        if similarity < ARCHIVAL_DEDUP_COSINE_THRESHOLD or target_id in reserved_ids:
            continue
        dedup_targets[index] = target_id
        reserved_ids.add(target_id)
        logger.info(
            "archival add deduplicated onto existing row",
            event="memory_archival_dedup_redirect",
            data={
                "user_id": user_id,
                "scope": operation.scope,
                "agent_id": operation.agent_id,
                "target_id": target_id,
                "similarity": round(similarity, 4),
            },
        )

    mutations: list[MemoryMutationData] = []
    for index, (operation, canonical_id) in enumerate(zip(operations, canonical_ids, strict=True)):
        redirect_id = dedup_targets.get(index)
        mutations.append(
            MemoryMutationData(
                action="update" if redirect_id is not None else operation.action,
                id=redirect_id if redirect_id is not None else canonical_id,
                scope=operation.scope,
                agent_id=operation.agent_id,
                kind=operation.kind,
                content=operation.content,
                source_conversation_id=(source_conversation_id if operation.action in {"add", "update"} else None),
                valid_until=operation.valid_until,
                set_valid_until=operation.set_valid_until or redirect_id is not None,
                content_embedding=embeddings_by_index.get(index),
                dedup_redirect=redirect_id is not None,
            )
        )
    operation_results = await db.apply_memory_operations(user_id, mutations)
    _invalidate_memory_prompt_cache(user_id)
    return operation_results


async def recall_archival(
    user_id: str,
    query: str,
    *,
    agent_id: str | None = None,
    limit: int = 10,
    min_score: float = 0.0,
) -> list[str] | None:
    """Return matching archival memories ranked by hybrid (vector + FTS) recall.

    ``min_score`` floors ONLY the semantic (cosine, 0..1) branch pre-fusion; the
    keyword branch is never floored. See :func:`recall_archival_matches`.
    """
    matches = await recall_archival_matches(
        user_id,
        query,
        agent_id=agent_id,
        limit=limit,
        min_score=min_score,
    )
    if matches is None:
        return None
    return [match.content for match in matches]


async def recall_archival_matches(
    user_id: str,
    query: str,
    *,
    agent_id: str | None = None,
    limit: int = 10,
    min_score: float = 0.0,
) -> list[ArchivalRecallMatch] | None:
    """Structured hybrid archival recall across user scope plus optional agent scope.

    ``min_score`` is the pre-fusion relevance floor on the semantic (cosine,
    0..1) branch ONLY; the keyword (FTS) branch is returned unfiltered, so a high
    floor never discards a strong keyword-only hit. The returned ``score`` is the
    fused/branch score for whichever path produced a match and is NOT comparable
    across the hybrid, keyword-degraded, and empty-query ("view all") paths.
    """
    # Embed the query for the semantic branch; empty/whitespace queries are the
    # "view all" path and skip the vector branch (the DB layer orders by
    # scope-then-recency in that case). A read-path embedding failure degrades
    # to keyword-only recall (the DB layer skips the vector branch when
    # query_embedding is None) so an embedder outage can't crash a caller that
    # bypasses the shared auto-recall boundary (e.g. the recall_memory tool).
    # Writes still fail loudly — they must never persist a NULL archival vector.
    search_text = query.strip()
    query_embedding: list[float] | None = None
    if search_text:
        try:
            query_embedding = await embed_memory_query(search_text)
        except Exception as exc:  # noqa: BLE001 — degrade to keyword-only when the embedder is unavailable
            logger.warning(
                "archival recall query embedding failed; falling back to keyword-only",
                event="memory_recall_embedding_failed",
                data={"error": str(exc)},
            )
    db = await get_database()
    # The DB recall SQL hard-filters ``kind='archival'`` and the union scope, so
    # the returned matches already carry a trusted shape — return them directly.
    return await db.recall_archival_memories(
        user_id,
        query,
        agent_id=agent_id,
        limit=limit,
        min_score=min_score,
        query_embedding=query_embedding,
    )
