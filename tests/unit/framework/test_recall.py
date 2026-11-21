"""Sanity tests for the archival recall SQL constants and fusion helper."""

from datetime import datetime

from framework.database._memory_mixin import ARCHIVAL_RECALL_SQL, ARCHIVAL_SCOPE_CANDIDATES_SQL, ARCHIVAL_VECTOR_SQL
from framework.memory.recall import MemoryRecallMatch, fuse_archival_matches


def _match(memory_id: str, content: str, score: float, *, scope: str = "user", agent_id: str | None = None):
    return MemoryRecallMatch(
        id=memory_id,
        scope=scope,
        agent_id=agent_id,
        kind="archival",
        content=content,
        score=score,
        updated_at=datetime(2026, 1, 1),
    )


def test_fuse_archival_matches_ranks_branch_overlap_first():
    semantic = [_match("a", "alpha", 0.9), _match("b", "beta", 0.5)]
    keyword = [_match("a", "alpha", 0.3), _match("c", "gamma", 0.8)]

    fused = fuse_archival_matches(semantic, keyword, limit=10)

    ids = [match.id for match in fused]
    assert ids[0] == "a"  # present in both branches → highest RRF score
    assert set(ids) == {"a", "b", "c"}
    assert all(match.kind == "archival" for match in fused)


def test_fuse_archival_matches_preserves_canonical_fields_and_truncates():
    semantic = [_match("a", "alpha", 0.9, scope="agent", agent_id="agent-x")]
    keyword = [_match("a", "alpha", 0.3, scope="agent", agent_id="agent-x"), _match("b", "beta", 0.8)]

    fused = fuse_archival_matches(semantic, keyword, limit=1)

    assert len(fused) == 1
    top = fused[0]
    assert (top.id, top.scope, top.agent_id, top.content) == ("a", "agent", "agent-x", "alpha")


def test_fuse_archival_matches_empty_branches_return_empty():
    assert fuse_archival_matches([], [], limit=10) == []


def test_archival_recall_sql_guards_empty_tsquery_with_nullif():
    assert "NULLIF(replace(plainto_tsquery('english', :query)::text, '&', '|'), '')::tsquery" in ARCHIVAL_RECALL_SQL
    assert "replace(plainto_tsquery('english', :query)::text, '&', '|')::tsquery" not in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_threads_keyword_bind_params():
    # The keyword branch no longer applies the ``min_score`` floor — that moved
    # to the semantic branch (``ARCHIVAL_VECTOR_SQL``).
    for param in (":user_id", ":agent_id", ":query", ":limit"):
        assert param in ARCHIVAL_RECALL_SQL
    assert ":min_score" not in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_targets_memory_rows():
    assert "FROM memories" in ARCHIVAL_RECALL_SQL
    assert "kind = 'archival'" in ARCHIVAL_RECALL_SQL
    assert "source_conversation_id" in ARCHIVAL_RECALL_SQL
    assert "valid_until IS NULL OR valid_until >" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_handles_empty_query_branch():
    assert "WHEN :query = '' THEN 1.0" in ARCHIVAL_RECALL_SQL
    assert ":query = ''\n      OR" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_orders_user_scope_above_agent_scope():
    assert "CASE WHEN scope = 'user' THEN 0 ELSE 1 END" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_guards_agent_branch_against_null_agent_id():
    assert "CAST(:agent_id AS TEXT) IS NOT NULL" in ARCHIVAL_RECALL_SQL


def test_archival_vector_sql_targets_memory_rows_with_embedding():
    assert "FROM memories" in ARCHIVAL_VECTOR_SQL
    assert "kind = 'archival'" in ARCHIVAL_VECTOR_SQL
    assert "content_embedding IS NOT NULL" in ARCHIVAL_VECTOR_SQL
    assert "content_embedding_model = :embedding_model" in ARCHIVAL_VECTOR_SQL
    assert "source_conversation_id" in ARCHIVAL_VECTOR_SQL
    assert "valid_until IS NULL OR valid_until >" in ARCHIVAL_VECTOR_SQL


def test_archival_vector_sql_uses_cosine_distance_and_casts_embedding():
    assert "ORDER BY content_embedding <=> CAST(:query_embedding AS vector)" in ARCHIVAL_VECTOR_SQL


def test_archival_vector_sql_floors_on_semantic_min_score():
    assert (
        "(1 - (content_embedding <=> CAST(:query_embedding AS vector))) >= CAST(:min_score AS double precision)"
        in ARCHIVAL_VECTOR_SQL
    )


def test_archival_vector_sql_guards_agent_branch_against_null_agent_id():
    assert "CAST(:agent_id AS TEXT) IS NOT NULL" in ARCHIVAL_VECTOR_SQL


def test_expiry_filters_recall_candidates():
    assert "valid_until IS NULL OR valid_until >" in ARCHIVAL_SCOPE_CANDIDATES_SQL


def test_embedding_model_filter_is_semantic_only() -> None:
    assert "content_embedding_model" not in ARCHIVAL_RECALL_SQL
    assert "content_embedding_model = :embedding_model" in ARCHIVAL_VECTOR_SQL
    assert "content_embedding_model = :embedding_model" in ARCHIVAL_SCOPE_CANDIDATES_SQL
