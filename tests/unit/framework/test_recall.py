"""Sanity tests for the archival recall SQL constants and fusion helper."""

from datetime import datetime
from typing import Any

import pytest

from framework.memory.embedding import MEMORY_EMBEDDING_MODEL
from framework.memory.recall import (
    ARCHIVAL_RECALL_SQL,
    ARCHIVAL_SCOPE_BATCH_NEAREST_SQL,
    ARCHIVAL_SCOPE_CANDIDATES_SQL,
    ARCHIVAL_VECTOR_SQL,
    ArchivalRecall,
    ArchivalRecallMatch,
    fuse_archival_matches,
)
from tests.utils.postgresql_helpers import make_postgresql_db


def _match(memory_id: str, content: str, score: float, *, scope: str = "user", agent_id: str | None = None):
    return ArchivalRecallMatch(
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
    assert "deleted_at IS NULL" in ARCHIVAL_RECALL_SQL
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
    assert "deleted_at IS NULL" in ARCHIVAL_VECTOR_SQL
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


def test_expiry_filters_recall_candidates_but_not_write_dedup():
    expiry_filter = "valid_until IS NULL OR valid_until >"

    assert expiry_filter in ARCHIVAL_SCOPE_CANDIDATES_SQL
    assert expiry_filter not in ARCHIVAL_SCOPE_BATCH_NEAREST_SQL


def test_embedding_model_filter_is_semantic_only() -> None:
    assert "content_embedding_model" not in ARCHIVAL_RECALL_SQL
    assert "content_embedding_model = :embedding_model" in ARCHIVAL_VECTOR_SQL
    assert "content_embedding_model = :embedding_model" in ARCHIVAL_SCOPE_CANDIDATES_SQL
    assert "content_embedding_model = probes.query_embedding_model" in ARCHIVAL_SCOPE_BATCH_NEAREST_SQL


class _RecordingSession:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    async def execute(self, statement, params: Any | None = None):
        self.calls.append((statement, params or {}))

        class _Result:
            def scalar_one(self_inner) -> int:  # noqa: N805
                return 1

            def mappings(self_inner):  # noqa: N805
                class _Empty:
                    def all(self_inner2) -> list[Any]:  # noqa: N805
                        return []

                return _Empty()

        return _Result()


class _SessionCtx:
    def __init__(self, session: _RecordingSession) -> None:
        self._session = session

    async def __aenter__(self) -> _RecordingSession:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


@pytest.mark.asyncio
async def test_recall_archival_memories_binds_none_for_agent_id_when_no_agent():
    db = make_postgresql_db()
    session = _RecordingSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    await db.recall_archival_memories("u1", "renewal", agent_id=None, limit=10, min_score=0.25)

    _, fts_params = session.calls[-1]
    assert fts_params["agent_id"] is None


@pytest.mark.asyncio
async def test_recall_archival_memories_runs_keyword_only_without_embedding():
    db = make_postgresql_db()
    session = _RecordingSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    await db.recall_archival_memories("u1", "renewal", agent_id=None, limit=10, min_score=0.25)

    executed = "\n".join(str(statement) for statement, _ in session.calls)
    assert "content_tsvector" in executed
    assert "content_embedding <=>" not in executed


@pytest.mark.asyncio
async def test_recall_archival_memories_runs_both_branches_with_embedding():
    db = make_postgresql_db()
    session = _RecordingSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    await db.recall_archival_memories(
        "u1",
        "renewal",
        agent_id=None,
        limit=10,
        min_score=0.25,
        query_embedding=[0.1, 0.2, 0.3],
        query_embedding_model=MEMORY_EMBEDDING_MODEL,
    )

    executed = [(str(statement), params) for statement, params in session.calls]
    blob = "\n".join(sql for sql, _ in executed)
    assert "content_tsvector" in blob  # keyword branch ran
    assert "content_embedding <=>" in blob  # semantic branch ran
    vector_params = [params for sql, params in executed if "content_embedding <=>" in sql][0]
    # Embedding is bound as a pgvector text literal for the CAST(... AS vector).
    assert vector_params["query_embedding"] == "[0.1,0.2,0.3]"
    assert vector_params["embedding_model"] == MEMORY_EMBEDDING_MODEL


@pytest.mark.asyncio
async def test_recall_archival_memories_degrades_to_keyword_when_vector_branch_fails():
    from sqlalchemy.exc import SQLAlchemyError

    class _VectorFailsSession(_RecordingSession):
        async def execute(self, statement, params=None):
            if "content_embedding <=>" in str(statement):
                raise SQLAlchemyError("hnsw index broken")
            return await super().execute(statement, params)

    db = make_postgresql_db()
    session = _VectorFailsSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    # A vector-branch failure must degrade to keyword-only rather than raising —
    # the keyword branch already ran, so the result is its (here empty) matches.
    result = await db.recall_archival_memories(
        "u1",
        "renewal",
        agent_id=None,
        limit=10,
        min_score=0.25,
        query_embedding=[0.1, 0.2],
        query_embedding_model=MEMORY_EMBEDDING_MODEL,
    )

    assert result == ArchivalRecall(matches=[], search="keyword_only")
    blob = "\n".join(str(statement) for statement, _ in session.calls)
    assert "content_tsvector" in blob  # keyword branch ran before the vector failure


@pytest.mark.asyncio
async def test_recall_archival_memories_binds_agent_id_when_agent_present():
    db = make_postgresql_db()
    session = _RecordingSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    await db.recall_archival_memories("u1", "renewal", agent_id="agent-x", limit=10, min_score=0.25)

    _, fts_params = session.calls[-1]
    assert fts_params["agent_id"] == "agent-x"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_limit", [0, -1, -100])
async def test_recall_archival_memories_rejects_non_positive_limit(bad_limit: int):
    db = make_postgresql_db()
    with pytest.raises(ValueError, match="limit must be a positive integer"):
        await db.recall_archival_memories(
            "u1",
            "query",
            agent_id=None,
            limit=bad_limit,
            min_score=0.0,
        )
