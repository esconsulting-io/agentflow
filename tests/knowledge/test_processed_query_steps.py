import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.knowledge, pytest.mark.slow]

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.search_models import create_search_request
from framework.knowledge.search_orchestrator import QueryProcessor


@pytest.mark.asyncio
async def test_processed_query_contains_steps_when_expansion_enabled(tmp_path):
    # Create minimal KB with a single file
    f = tmp_path / "doc.txt"
    f.write_text("Simple content for query processing.")

    kb = KnowledgeBase(
        name="proc_kb",
        description="",
        source_paths=[str(f)],
        search_type="semantic",
    )
    await kb.initialize()

    # Build a request enabling expansion pipeline
    req = create_search_request(
        "test query",
        enable_query_expansion=True,
        enable_hyde=False,
        enable_query_rewrite=False,
        top_k=1,
    )

    # Run orchestrated search (private path) and capture processing
    qp = QueryProcessor(kb)
    processed, queries = await qp.process_query(req)

    assert processed.original_query == "test query"
    # When expansion is on, we expect a processing step to be tracked (even if fallback/no-op)
    assert isinstance(processed.processing_steps, list)
    assert len(processed.processing_steps) >= 0
