"""Postgres FTS-backed archival memory recall."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, kw_only=True)
class ArchivalMemoryMatch:
    """One archival memory above ``min_score``, as returned by the DB layer."""

    memory_id: str
    scope: str
    agent_id: str | None
    kind: str
    content: str
    score: float
    updated_at: datetime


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


# Empty query returns memories in stable scope-priority + updated_at order with
# score 1.0 (the score is meaningless for "view all" but the ranking still
# needs to be deterministic). ``min_score`` is bypassed in that branch.
#
# User-scope rows rank above agent-scope rows on score ties via the secondary
# sort key — preserves the priority the BM25-lite path enforced in Python.
#
# ``min_score`` is a required float (callers default to ``0.0`` for "no
# floor"); no NULL guard needed.
#
# Agent-scope branch is guarded by ``CAST(:agent_id AS TEXT) IS NOT NULL`` so
# callers without an agent bind ``None`` and the OR collapses to the user-scope
# branch only.
ARCHIVAL_RECALL_SQL = f"""
SELECT
    id::text AS memory_id,
    scope,
    agent_id,
    kind,
    content,
    updated_at,
    CASE
        WHEN :query = '' THEN 1.0
        ELSE ts_rank(content_tsvector, {FTS_QUERY_TSQUERY_SQL})
    END AS score
FROM memories
WHERE owner_user_id = :user_id
  AND kind = 'archival'
  AND deleted_at IS NULL
  AND (
      scope = 'user'
      OR (
          CAST(:agent_id AS TEXT) IS NOT NULL
          AND scope = 'agent'
          AND agent_id = :agent_id
      )
  )
  AND (
      :query = ''
      OR content_tsvector @@ {FTS_QUERY_TSQUERY_SQL}
  )
  AND (
      :query = ''
      OR ts_rank(content_tsvector, {FTS_QUERY_TSQUERY_SQL}) >= CAST(:min_score AS double precision)
  )
ORDER BY
    score DESC,
    CASE WHEN scope = 'user' THEN 0 ELSE 1 END,
    updated_at DESC
LIMIT :limit
"""
