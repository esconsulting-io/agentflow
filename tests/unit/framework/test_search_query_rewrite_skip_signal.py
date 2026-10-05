"""Regression: enable_query_rewrite no-ops when no llm_service is registered
must surface in the response metadata, not skip silently.

Previously, when the user explicitly opted in via ``enable_query_rewrite=True``
but the ``ServiceRegistry`` had no ``llm_service`` registered,
``QueryProcessor._should_use_query_rewrite`` returned ``False`` and the search
proceeded without rewriting — with no signal back to the caller. The fix logs
a warning, records ``query_rewrite_skipped`` in the orchestrator's processing
metadata + ``SearchResponse.debug_info``, and surfaces an
``llm_processors_skipped`` block in ``multi_kb_search`` advanced_features.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.knowledge.base import Document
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


@pytest.mark.asyncio
async def test_query_rewrite_skip_surfaces_in_search_response_debug_info():
    """SearchOrchestrator.search() must expose query_rewrite_skipped in debug_info."""
    from framework.knowledge.search_orchestrator import SearchOrchestrator

    kb = _build_kb_without_llm_service()
    kb._initialized = True

    # Stub out the executor + result processor: we don't care about ranking
    # here, just that the skip is surfaced in the SearchResponse metadata.
    fake_doc = Document(id="d1", content="x", metadata={"score": 0.5, "source": "semantic"})

    orchestrator = SearchOrchestrator(kb)
    orchestrator.search_executor.execute_searches = AsyncMock(return_value=([], None))
    orchestrator.result_processor.process_results = AsyncMock(return_value=[fake_doc])

    request = SearchParams(query="hello", enable_query_rewrite=True)
    response = await orchestrator.search(request)

    assert response.debug_info.get("query_rewrite_skipped") == "no_llm_service"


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


@pytest.mark.asyncio
async def test_multi_kb_search_surfaces_skip_in_advanced_features():
    """multi_kb_search.search_multiple_kbs must include llm_processors_skipped
    when the user opted in to LLM-dependent processors but no llm_service is registered.
    """
    from framework.knowledge.multi_kb_search import search_multiple_kbs

    # Verify the registry is clean (fixture should have removed llm_service)
    assert not ServiceRegistry.has("llm_service")

    class _FakeKB:
        def __init__(self) -> None:
            self.id = "kb_1"
            self.name = "fake-kb"
            self.source_type = "file"
            self._initialized = True

        async def initialize(self) -> None:
            self._initialized = True

        async def search(self, **_kwargs: Any) -> list[Document]:
            return [
                Document(
                    id="d1",
                    content="hello",
                    metadata={"score": 0.5, "kb_name": "fake-kb", "source_file": "f.txt"},
                )
            ]

    params = SearchParams(
        query="hello",
        enable_query_rewrite=True,
        enable_query_expansion=True,
        enable_hyde=True,
    )

    result = await search_multiple_kbs(knowledge_bases=[_FakeKB()], params=params, limit=5)

    advanced = result["search_metadata"]["advanced_features"]
    assert "llm_processors_skipped" in advanced, f"llm_processors_skipped missing from advanced_features: {advanced!r}"
    skip_block = advanced["llm_processors_skipped"]
    assert skip_block["reason"] == "no_llm_service"
    assert set(skip_block["requested"]) == {"query_rewrite", "query_expansion", "hyde"}


@pytest.mark.asyncio
async def test_multi_kb_search_no_skip_when_user_did_not_opt_in():
    """If the user didn't request any LLM-dependent processors, no skip block."""
    from framework.knowledge.multi_kb_search import search_multiple_kbs

    assert not ServiceRegistry.has("llm_service")

    class _FakeKB:
        def __init__(self) -> None:
            self.id = "kb_1"
            self.name = "fake-kb"
            self.source_type = "file"
            self._initialized = True

        async def initialize(self) -> None:
            self._initialized = True

        async def search(self, **_kwargs: Any) -> list[Document]:
            return [
                Document(
                    id="d1",
                    content="hello",
                    metadata={"score": 0.5, "kb_name": "fake-kb", "source_file": "f.txt"},
                )
            ]

    # All LLM-dependent flags false (defaults)
    params = SearchParams(query="hello")
    result = await search_multiple_kbs(knowledge_bases=[_FakeKB()], params=params, limit=5)

    advanced = result["search_metadata"]["advanced_features"]
    assert "llm_processors_skipped" not in advanced
