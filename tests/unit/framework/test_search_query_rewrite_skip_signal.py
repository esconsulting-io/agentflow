"""Regression: enable_query_rewrite no-ops when no llm_service is registered
must surface in the response metadata, not skip silently.

Previously, when the user explicitly opted in via ``enable_query_rewrite=True``
but the ``ServiceRegistry`` had no ``llm_service`` registered,
``QueryProcessor._should_use_query_rewrite`` returned ``False`` and the search
proceeded without rewriting — with no signal back to the caller. The fix logs
a warning, records ``query_rewrite_skipped`` in the orchestrator's processing
metadata, and surfaces an
``llm_processors_skipped`` block in ``multi_kb_search`` advanced_features.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.knowledge.search_models import SearchParams
from framework.services.service_registry import ServiceRegistry

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _clean_service_registry():
    """Ensure no stray llm_service registration leaks between tests."""
    snapshot = dict(ServiceRegistry._services)
    ServiceRegistry._services.pop("llm_service", None)
    yield
    ServiceRegistry._services.clear()
    ServiceRegistry._services.update(snapshot)


def _build_kb_without_llm_service():
    """A KB stub whose query_rewriter is None (mirrors no llm_service registered)."""
    kb = MagicMock()
    kb.name = "test-kb"
    kb.query_rewriter = None  # Mimics knowledge_base.query_rewriter property when llm_service missing
    return kb


@pytest.mark.asyncio
async def test_query_rewrite_skipped_recorded_in_processing_metadata():
    from framework.knowledge.search_orchestrator import QueryProcessor

    kb = _build_kb_without_llm_service()
    processor = QueryProcessor(kb)

    request = SearchParams(query="hello", enable_query_rewrite=True)

    processed, queries = await processor.process_query(request)

    assert "query_rewrite_skipped" in processed.processing_steps
    assert processed.processing_metadata["query_rewrite_skipped"] == {"reason": "no_llm_service"}
    # Query should still pass through unchanged — search must not fail.
    assert queries == ["hello"]
    assert processed.processed_query == "hello"


def test_query_rewrite_still_runs_when_llm_service_registered():
    """Sanity: when query_rewriter exists, the skip flag must NOT be set."""
    from framework.knowledge.search_orchestrator import QueryProcessor

    kb = MagicMock()
    kb.name = "test-kb"

    rewriter = MagicMock()
    rewriter.rewrite = AsyncMock(return_value="hello world")
    kb.query_rewriter = rewriter

    processor = QueryProcessor(kb)
    request = SearchParams(query="hello", enable_query_rewrite=True, conversation_history=[])

    import asyncio

    processed, _ = asyncio.run(processor.process_query(request))

    assert "query_rewrite_skipped" not in processed.processing_steps
    assert "query_rewrite_skipped" not in processed.processing_metadata
