"""Postgres FTS-backed archival memory recall.

Each ``memory_blocks`` row stores a whole archival block as ``content`` and
exposes a generated ``content_tsvector`` column (see migration 0064). Recall
ranks blocks by ``ts_rank(content_tsvector, plainto_tsquery('english', :q))``
where the query is rewritten with OR semantics — same pattern that the KB
pgvector keyword path uses (``framework/knowledge/vectordb/pgvector_db.py``)
so the score distribution and lenient matching behaviour stay consistent
across recall paths.

The match unit is the **whole block**, not per-line snippets — there is at
most one archival block per ``(owner_user_id, subject_type, subject_id)``,
and the LLM is the one summarising the matched content into a response.
"""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, kw_only=True)
class ArchivalBlockMatch:
    """One archival block above ``min_score``, as returned by the DB layer."""

    block_id: str
    subject_type: str
    subject_id: str
    block_type: str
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


# Empty query returns blocks in stable scope-priority + updated_at order with
# score 1.0 (the score is meaningless for "view all" but the ranking still
# needs to be deterministic). ``min_score`` is bypassed in that branch.
#
# User-scope blocks rank above agent-scope on score ties via the secondary
# sort key — preserves the priority the BM25-lite path enforced in Python.
#
# ``min_score`` is a required float (callers default to ``0.0`` for "no
# floor"); no NULL guard needed.
#
# Agent-scope branch is guarded by ``CAST(:agent_subject_id AS TEXT) IS NOT
# NULL`` so callers without an agent bind ``None`` and the OR collapses to
# the user-scope branch only — no chance of an agent-scope block with
# ``subject_id = ''`` leaking in.
ARCHIVAL_RECALL_SQL = f"""
SELECT
    id::text AS block_id,
    subject_type,
    subject_id,
    block_type,
    content,
    updated_at,
    CASE
        WHEN :query = '' THEN 1.0
        ELSE ts_rank(content_tsvector, {FTS_QUERY_TSQUERY_SQL})
    END AS score
FROM memory_blocks
WHERE owner_user_id = :user_id
  AND block_type = :block_type
  AND content <> ''
  AND (
      (subject_type = 'user' AND subject_id = :user_id)
      OR (
          CAST(:agent_subject_id AS TEXT) IS NOT NULL
          AND subject_type = 'agent'
          AND subject_id = :agent_subject_id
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
    CASE WHEN subject_type = 'user' THEN 0 ELSE 1 END,
    updated_at DESC
LIMIT :limit
"""
