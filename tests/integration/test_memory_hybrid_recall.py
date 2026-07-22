"""Integration tests for hybrid (vector + FTS) archival memory recall.

These exercise the real recall path end to end: write archival memories (which
embed synchronously), then recall against a live PostgreSQL/pgvector database.
The semantic-match cases call the real embedder, so they need a configured
embedding provider (``real_api``) in addition to ``DATABASE_URL`` + ``TENANT``.

Run with, e.g.::

    DATABASE_URL=postgresql+asyncpg://... TENANT=syncly OPENAI_API_KEY=... \\
        uv run pytest tests/integration/test_memory_hybrid_recall.py -m real_api
"""

import os
import uuid

import pytest

from framework.context.tool_context import set_tenant_context
from framework.database.connection import get_current_tenant, get_database, set_current_tenant
from framework.memory.embedding import embed_memory_query
from framework.memory.memory_service import create_memory, recall_archival_matches

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT not set",
    ),
]


@pytest.fixture(autouse=True)
def _tenant_context():
    """Scope the DB to the configured tenant and expose it to the embedder."""
    tenant = os.getenv("TENANT")
    previous = get_current_tenant()
    set_current_tenant(tenant)
    set_tenant_context(tenant)
    try:
        yield
    finally:
        set_current_tenant(previous)


def _user() -> str:
    return f"hybrid-recall-test-{uuid.uuid4().hex[:12]}"


@pytest.mark.asyncio
async def test_zero_archival_returns_none():
    user_id = _user()
    # A core memory exists but archival recall counts only archival rows.
    await create_memory(user_id, "Prefers concise answers.", "core")

    assert await recall_archival_matches(user_id, "anything") is None


@pytest.mark.asyncio
async def test_empty_query_returns_all_user_before_agent():
    user_id = _user()
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    await create_memory(user_id, "Acme renewal closes 2026-09-30.", "archival")
    await create_memory(user_id, "Use bullet lists for this agent.", "archival", scope="agent", agent_id=agent_id)

    matches = await recall_archival_matches(user_id, "", agent_id=agent_id, limit=10)

    assert matches is not None
    assert len(matches) == 2
    # Empty query → score 1.0, user scope ordered before agent scope.
    assert [match.scope for match in matches] == ["user", "agent"]
    assert all(match.score == 1.0 for match in matches)


@pytest.mark.asyncio
async def test_semantic_match_that_keyword_only_would_miss():
    user_id = _user()
    # No lexical overlap with the query below ("approve"/"contract"/"extension"
    # vs "sign-off"/"authority"/"renewals") so the FTS branch cannot match — the
    # hit must come from the semantic branch.
    await create_memory(user_id, "Renewal sign-off authority sits with the VP of Finance.", "archival")
    await create_memory(user_id, "Office snacks are restocked on Fridays.", "archival")

    matches = await recall_archival_matches(user_id, "who approves contract extensions", limit=5)

    assert matches is not None
    contents = [match.content for match in matches]
    assert any("VP of Finance" in content for content in contents)


@pytest.mark.asyncio
async def test_user_scope_isolation():
    owner = _user()
    other = _user()
    await create_memory(owner, "Owner's private account note: Globex pricing.", "archival")

    # A different user must never recall the owner's memory.
    assert await recall_archival_matches(other, "Globex pricing") is None


@pytest.mark.asyncio
async def test_agent_scope_isolation():
    user_id = _user()
    agent_a = f"agent-{uuid.uuid4().hex[:8]}"
    agent_b = f"agent-{uuid.uuid4().hex[:8]}"
    await create_memory(user_id, "Agent A tuning: prefer afternoon slots.", "archival", scope="agent", agent_id=agent_a)

    # Recalling as agent B sees no archival rows at all (no user-scope rows
    # exist either) → None.
    assert await recall_archival_matches(user_id, "afternoon slots", agent_id=agent_b) is None

    # Recalling as agent A surfaces it.
    matches = await recall_archival_matches(user_id, "afternoon slots", agent_id=agent_a)
    assert matches is not None
    assert any("afternoon slots" in match.content for match in matches)


@pytest.mark.asyncio
async def test_vector_branch_runs_under_ef_search_set_local():
    """The semantic branch issues ``SET LOCAL hnsw.ef_search`` in the same
    transaction as the vector SELECT. Drive the DB layer directly with a real
    embedding to prove that statement is valid SQL and does not break the read
    (a wrong-transaction SET LOCAL would be an inert no-op, not an error, but a
    malformed SET or a closed transaction would raise here)."""
    user_id = _user()
    await create_memory(user_id, "Contoso prefers quarterly business reviews.", "archival")

    db = await get_database()
    embedding = await embed_memory_query("how often does Contoso want reviews")
    matches = await db.recall_archival_memories(
        user_id,
        "how often does Contoso want reviews",
        limit=5,
        query_embedding=embedding,
    )

    assert matches is not None
    assert any("Contoso" in m.content for m in matches)


@pytest.mark.asyncio
async def test_min_score_floors_semantic_branch():
    user_id = _user()
    await create_memory(user_id, "Northwind account uses net-60 payment terms.", "archival")

    # An unrelated query with no lexical overlap: at min_score=0.0 the semantic
    # branch still surfaces the row; an impossibly high cosine floor filters it,
    # and with no keyword match the result collapses to empty.
    query = "favorite color of the sky"
    loose = await recall_archival_matches(user_id, query, min_score=0.0)
    floored = await recall_archival_matches(user_id, query, min_score=0.99)

    assert loose is not None and len(loose) >= 1
    assert floored == []
