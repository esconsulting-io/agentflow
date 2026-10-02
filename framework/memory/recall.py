"""Hybrid (pgvector + Postgres FTS) archival memory recall.

The recall blends two branches over the ``memories`` table:

* a **semantic** branch — cosine similarity against ``content_embedding``,
  floored by ``min_score`` (the same pre-fusion threshold KB hybrid search
  applies to its semantic candidates), and
* a **keyword** branch — ``ts_rank`` FTS scoring.

Both branches are wrapped as lightweight ``Document``s and combined with the
shared :class:`ReciprocalRankFusion` used by the knowledge base, so memory
reuses one fusion implementation instead of forking it. The empty-query "return
all" view skips the semantic branch and uses the keyword branch's deterministic
scope-then-recency ordering alone.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

# NOTE: the knowledge-base ``Document`` / ``ReciprocalRankFusion`` imports are
# deferred into ``fuse_archival_matches`` on purpose. This module is imported by
# the database layer (``framework.database.postgresql``) during connection
# bootstrap; keeping it free of top-level KB imports avoids coupling that
# bootstrap to the heavier knowledge/embedder import graph.


@dataclass(frozen=True, kw_only=True)
class ArchivalRecallMatch:
    """One ranked archival-memory result from the database recall layer.

    This is the single recall match shape shared across the DB layer, the
    ``memory_service`` recall functions, and the ``/memories/recall`` endpoint.
    ``score`` is the per-row relevance score for the path that produced it (RRF
    in the hybrid path, ts_rank/1.0 in the keyword path) and is not comparable
    across paths.
    """

    id: str
    scope: Literal["user", "agent"]
    agent_id: str | None
    kind: Literal["core", "archival"]
    content: str
    score: float
    updated_at: datetime
    source_conversation_id: str | None = None
    valid_until: datetime | None = None


RecallSearchMode = Literal["hybrid", "keyword_only", "list"]


@dataclass(frozen=True, kw_only=True)
class ArchivalRecall:
    """Ranked archival matches plus the search that produced them.

    ``search`` is ``hybrid`` when the semantic and keyword branches were fused, ``keyword_only`` when the query
    embedding or the semantic branch was unavailable, and ``list`` for the empty-query view-all ordering.
    """

    matches: list[ArchivalRecallMatch]
    search: RecallSearchMode


@dataclass(frozen=True, kw_only=True)
class CoreRecall:
    """Core memories matching a query (every core memory for an empty query), and whether any core memory exists."""

    matches: list[ArchivalRecallMatch]
    stored: bool


def build_archival_recall_items(matches: list[ArchivalRecallMatch]) -> list[dict[str, Any]]:
    """Project ranked matches into the runtime archival-recall contract."""
    return [
        {
            "id": match.id,
            "content": match.content,
            "source_conversation_id": match.source_conversation_id,
            "scope": match.scope,
            "agent_id": match.agent_id,
        }
        for match in matches
    ]


def build_archival_memory_block(recall_items: list[dict[str, Any]]) -> str | None:
    """Render recalled archival memories for the agent prompt."""
    if not recall_items:
        return None
    from framework.prompts.system_context import data_provenance_disclosure, named_context_block

    body = data_provenance_disclosure(
        "\n".join(item["content"] for item in recall_items),
        source="recalled memory",
    )
    return named_context_block("archival_memory", body)


def build_archival_recall_metadata(
    recall_items: list[dict[str, Any]],
    *,
    owner_user_id: str | None,
) -> dict[str, Any] | None:
    """Build owner-scoped timeline metadata for recalled archival memories."""
    if not recall_items:
        return None
    if not isinstance(owner_user_id, str) or not owner_user_id or owner_user_id != owner_user_id.strip():
        raise ValueError("Archival recall metadata requires a canonical owner user id")
    return {
        "archival_recall": {
            "owner_user_id": owner_user_id,
            "count": len(recall_items),
            "memories": [
                {
                    "id": item["id"],
                    "content": item["content"],
                    "source_conversation_id": item["source_conversation_id"],
                }
                for item in recall_items
            ],
        }
    }


def vector_literal(vector: list[float]) -> str:
    """Render a vector as a pgvector text literal for ``CAST(... AS vector)`` binds.

    The codebase has no SQLAlchemy vector type, so all vector I/O binds the text
    literal and casts (mirrors ``framework.knowledge.vectordb.pgvector_db``).
    """
    return "[" + ",".join(str(float(component)) for component in vector) + "]"


# SQL fragment that rewrites a bind-parameter query string into a tsquery
# with OR semantics, with two guards baked in:
#  * ``replace(..., '&', '|')`` turns the default AND join from
#    ``plainto_tsquery`` into an OR — matches the looser ranking the KB
#    pgvector keyword path uses.
#  * ``NULLIF(..., '')`` traps stopword-only queries (e.g. ``"what is the"``)
#    that ``plainto_tsquery`` returns as the empty tsquery: ``''::tsquery``
#    raises ``syntax error in tsquery``, but ``NULL::tsquery`` is fine and
#    ``tsvector @@ NULL`` evaluates to NULL → the row is excluded by the
#    surrounding WHERE.
#
# The fragment references the same ``:query`` bind every site uses; embed it
# inline wherever a tsquery is built so both recall paths stay in sync.
FTS_QUERY_TSQUERY_SQL = "NULLIF(replace(plainto_tsquery('english', :query)::text, '&', '|'), '')::tsquery"


# Shared WHERE predicate for the recall queries: the active base filter for one memory kind plus the
# user-or-matching-agent scope union. The agent-scope arm is guarded by ``CAST(:agent_id AS TEXT) IS NOT NULL`` so
# callers without an agent bind ``None`` and the OR collapses to the user-scope arm only. Every recall query
# f-string-embeds this so their scope semantics stay character-identical.
def _recall_scope_filter(kind: Literal["core", "archival"]) -> str:
    return f"""\
owner_user_id = :user_id
  AND scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS TEXT)
  AND kind = '{kind}'
  AND deleted_at IS NULL
  AND (valid_until IS NULL OR valid_until > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC'))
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
    scope_partition_key,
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
"""


# Core memories have no embeddings, so they are matched by keyword only. Every active core row in the scope union
# is returned with a ``matched`` flag (always true for an empty query): the caller keeps the matching rows and still
# learns whether any core memory exists. The row count is bounded by the per-scope core character budget.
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
"""


# Semantic branch. Cosine similarity (``1 - distance``) against the archival
# row embeddings, ordered by raw distance so the HNSW ``vector_cosine_ops``
# index is usable. ``min_score`` is the pre-fusion relevance floor on the
# cosine scale (0..1). Rows without an embedding (e.g. not yet backfilled) are
# excluded here but still reachable via the keyword branch.
ARCHIVAL_VECTOR_SQL = f"""
SELECT
    id::text AS id,
    scope,
    agent_id,
    kind,
    content,
    source_conversation_id,
    valid_until,
    updated_at,
    (1 - (content_embedding <=> CAST(:query_embedding AS vector))) AS score
FROM memories
WHERE {_ARCHIVAL_SCOPE_FILTER}
  AND content_embedding IS NOT NULL
  AND content_embedding_model = :embedding_model
  AND (1 - (content_embedding <=> CAST(:query_embedding AS vector))) >= CAST(:min_score AS double precision)
ORDER BY content_embedding <=> CAST(:query_embedding AS vector), id
LIMIT :limit
"""


# Strict single-scope filter shared by sleep-time candidate selection and
# write-time dedup. Candidates add an expiry check below; dedup includes expired
# rows so renewing the same fact updates the existing row instead of duplicating
# it. ``agent_id`` is NULL for user scope and matched exactly for agent scope.
_ARCHIVAL_SINGLE_SCOPE_FILTER = """\
    owner_user_id = :user_id
  AND scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS TEXT)
  AND kind = 'archival'
  AND deleted_at IS NULL
  AND content_embedding IS NOT NULL
  AND content_embedding_model = :embedding_model
  AND scope = :scope
  AND agent_id IS NOT DISTINCT FROM CAST(:agent_id AS TEXT)"""


# Sleep-time consolidation candidate selection (G6). Returns the archival rows in
# one scope nearest the conversation slice's embedding, projecting the full
# ``MemoryData`` shape so the caller renders them exactly like a listed row.
ARCHIVAL_SCOPE_CANDIDATES_SQL = f"""
SELECT
    id::text AS id,
    owner_user_id,
    scope,
    agent_id,
    kind,
    content,
    source_conversation_id,
    scope_partition_key,
    valid_until,
    content_embedding_model,
    created_at,
    updated_at,
    deleted_at
FROM memories
WHERE {_ARCHIVAL_SINGLE_SCOPE_FILTER}
  AND (valid_until IS NULL OR valid_until > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC'))
ORDER BY content_embedding <=> CAST(:query_embedding AS vector), id
LIMIT :limit
"""


# Set-based variant of the write-time dedup probe used by sleep-time batches.
# Each input operation gets its nearest row independently; the database then
# reserves qualifying targets in input order so conflicts remain deterministic.
ARCHIVAL_SCOPE_BATCH_NEAREST_SQL = """
/* memory_batch_dedup */
WITH probes AS (
    SELECT
        operation_index,
        scope,
        agent_id,
        CAST(query_embedding AS vector) AS query_embedding,
        query_embedding_model
    FROM jsonb_to_recordset(CAST(:probes AS jsonb)) AS probe(
        operation_index integer,
        scope text,
        agent_id text,
        query_embedding text,
        query_embedding_model text
    )
)
SELECT
    probes.operation_index,
    nearest.memory_id,
    nearest.similarity
FROM probes
CROSS JOIN LATERAL (
    SELECT
        memories.id::text AS memory_id,
        (1 - (memories.content_embedding <=> probes.query_embedding)) AS similarity
    FROM memories
    WHERE memories.owner_user_id = :user_id
      AND memories.scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS TEXT)
      AND memories.kind = 'archival'
      AND memories.deleted_at IS NULL
      AND memories.content_embedding IS NOT NULL
      AND memories.content_embedding_model = probes.query_embedding_model
      AND memories.scope = probes.scope
      AND memories.agent_id IS NOT DISTINCT FROM probes.agent_id
    ORDER BY memories.content_embedding <=> probes.query_embedding, memories.id
    LIMIT 1
) AS nearest
ORDER BY probes.operation_index
"""


def fuse_archival_matches(
    semantic_matches: list[ArchivalRecallMatch],
    keyword_matches: list[ArchivalRecallMatch],
    *,
    limit: int,
) -> list[ArchivalRecallMatch]:
    """Fuse the semantic and keyword branches via Reciprocal Rank Fusion.

    Each branch is wrapped as ``Document``s keyed by ``memory_id`` so the shared
    KB fusion can rank them. Fusion only needs each doc's id (for ranking) and
    content; the fused order is mapped back onto the original matches (each row's
    canonical scope/kind/agent/updated_at), with the RRF score replacing the
    per-branch relevance score. The result is truncated to ``limit``.
    """
    from framework.knowledge.base import Document
    from framework.knowledge.mixins.result_fusion import ReciprocalRankFusion

    matches_by_id: dict[str, ArchivalRecallMatch] = {}

    def _wrap(matches: list[ArchivalRecallMatch]) -> list[tuple[Document, float]]:
        wrapped: list[tuple[Document, float]] = []
        for match in matches:
            matches_by_id.setdefault(match.id, match)
            wrapped.append((Document(id=match.id, content=match.content), match.score))
        return wrapped

    fused = ReciprocalRankFusion().fuse(_wrap(semantic_matches), _wrap(keyword_matches))

    fused_matches: list[ArchivalRecallMatch] = []
    for document, rrf_score in fused[:limit]:
        base = matches_by_id[document.id]
        fused_matches.append(
            ArchivalRecallMatch(
                id=base.id,
                scope=base.scope,
                agent_id=base.agent_id,
                kind=base.kind,
                content=base.content,
                score=float(rrf_score),
                updated_at=base.updated_at,
                source_conversation_id=base.source_conversation_id,
                valid_until=base.valid_until,
            )
        )
    return fused_matches
