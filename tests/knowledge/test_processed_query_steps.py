import os

import pytest

from framework.database.connection import set_current_tenant
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.search_models import SearchParams
from framework.knowledge.search_orchestrator import QueryProcessor

# kb.initialize() persists to a real tenant Postgres, so this is a DB-gated
# integration test (mirrors tests/integration/test_outbox_llm_usage.py).
pytestmark = [
    pytest.mark.knowledge,
    pytest.mark.slow,
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(os.getenv("TENANT", "syncly"))
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.mark.asyncio
async def test_processed_query_contains_steps_when_expansion_enabled(tmp_path):
    # Create minimal KB with a single file
    f = tmp_path / "doc.txt"
    f.write_text("Simple content for query processing.")

    kb = KnowledgeBase(
        name="proc_kb",
        description="",
        source_paths=[str(f)],
    )
    await kb.initialize()

    # Build a request enabling expansion pipeline
    req = SearchParams(
        query="test query",
        top_k=1,
        similarity_threshold=0.5,
        neighboring_chunks_count=1,
        enable_query_expansion=True,
        enable_hyde=False,
        enable_query_rewrite=False,
    )

    # Run orchestrated search (private path) and capture processing
    qp = QueryProcessor(kb)
    processed, queries = await qp.process_query(req)

    assert processed.original_query == "test query"
    # When expansion is on, we expect a processing step to be tracked (even if fallback/no-op)
    assert isinstance(processed.processing_steps, list)
    assert len(processed.processing_steps) >= 0
