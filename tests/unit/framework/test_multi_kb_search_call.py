"""Regression: multi_kb_search.search_multiple_kbs must call kb.search()
with the supported (query, params) kwargs only.

A previous revision passed an unsupported ``timeout_seconds`` kwarg. The
broad per-KB exception handler swallowed the resulting ``TypeError`` and
every multi-KB search silently returned zero results.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException
import pytest

from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams

pytestmark = [pytest.mark.unit]


class _FakeKB:
    def __init__(self, name: str = "fake-kb") -> None:
        self.id = "kb_1"
        self.name = name
        self._initialized = True
        self.search_calls: list[dict[str, Any]] = []

    async def initialize(self) -> None:
        self._initialized = True

    async def search(self, **kwargs: Any) -> list[Any]:
        self.search_calls.append(kwargs)
        return []


class _FakeEmbedder:
    def __init__(self) -> None:
        self.embed_queries_calls = 0

    async def embed_queries(self, queries: list[str]) -> list[list[float]]:
        self.embed_queries_calls += 1
        return [[float(index + 1)] for index, _query in enumerate(queries)]


class _FakeSearchKB(_FakeKB):
    def __init__(self, name: str, embedder: _FakeEmbedder) -> None:
        super().__init__(name)
        self.query_rewriter = None
        self.embedder = embedder


class _ColdSearchKB(_FakeSearchKB):
    def __init__(self, name: str, embedder: _FakeEmbedder) -> None:
        super().__init__(name, embedder)
        self._initialized = False
        self.initialization_modes: list[bool] = []

    async def initialize(self, *, load_source: bool = True) -> None:
        self.initialization_modes.append(load_source)
        self._initialized = True


@pytest.mark.asyncio
async def test_kb_search_called_without_timeout_kwarg() -> None:
    kb = _FakeKB()
    params = SearchParams(query="hello", top_k=5)

    await search_multiple_kbs(knowledge_bases=[kb], params=params, limit=5)

    assert len(kb.search_calls) == 1
    call = kb.search_calls[0]
    # Only the documented kwargs should reach kb.search; an unexpected
    # ``timeout_seconds`` here would TypeError and the broad except in
    # search_multiple_kbs would silently mask it as a per-KB failure.
    assert set(call) <= {"query", "params"}
    assert call["query"] == "hello"


@pytest.mark.asyncio
async def test_multi_kb_search_passes_arbitrary_metadata_filters_to_each_kb() -> None:
    first = _FakeKB("first")
    second = _FakeKB("second")
    params = SearchParams(query="handbook", top_k=5, metadata_filters={"team": "platform"})

    await search_multiple_kbs(knowledge_bases=[first, second], params=params, limit=5)

    assert first.search_calls[0]["params"].metadata_filters == {"team": "platform"}
    assert second.search_calls[0]["params"].metadata_filters == {"team": "platform"}


@pytest.mark.asyncio
async def test_multi_kb_search_does_not_share_embeddings_across_different_embedders() -> None:
    first_embedder = _FakeEmbedder()
    second_embedder = _FakeEmbedder()
    first_kb = _FakeSearchKB("first", first_embedder)
    second_kb = _FakeSearchKB("second", second_embedder)

    await search_multiple_kbs(
        knowledge_bases=[first_kb, second_kb],
        params=SearchParams(query="hello", top_k=5),
        limit=5,
    )

    assert first_embedder.embed_queries_calls == 0
    assert second_embedder.embed_queries_calls == 0
    assert len(first_kb.search_calls) == 1
    assert len(second_kb.search_calls) == 1
    first_params = first_kb.search_calls[0]["params"]
    second_params = second_kb.search_calls[0]["params"]
    assert first_params.precomputed_queries == ["hello"]
    assert second_params.precomputed_queries == ["hello"]
    assert first_params.precomputed_query_embeddings is None
    assert second_params.precomputed_query_embeddings is None


@pytest.mark.asyncio
async def test_cold_search_with_query_capabilities_uses_runtime_only_initialization() -> None:
    kb = _ColdSearchKB("website-source", _FakeEmbedder())

    await search_multiple_kbs(
        knowledge_bases=[kb],
        params=SearchParams(query="published policy", top_k=5),
        limit=5,
    )

    assert kb.initialization_modes == [False]
    assert len(kb.search_calls) == 1


@pytest.mark.asyncio
async def test_cold_kbs_share_one_query_precompute(monkeypatch) -> None:
    """Two cold KBs sharing an embedder run the query pipeline exactly ONCE.

    Fail-on-baseline: the shared precompute used to be gated on
    ``kbs[0]._initialized``, so a cold first KB skipped it entirely and every
    KB independently re-ran the full LLM query pipeline (N x cost per query).
    """
    from framework.knowledge.search_models import ProcessedQuery

    process_query_calls = {"count": 0}

    class _CountingQueryProcessor:
        def __init__(self, kb: Any) -> None:
            self.kb = kb

        async def process_query(self, request: SearchParams) -> tuple[ProcessedQuery, list[str]]:
            process_query_calls["count"] += 1
            processed = ProcessedQuery(original_query=request.query, processed_query=request.query)
            return processed, [request.query, f"{request.query} rephrased"]

    monkeypatch.setattr("framework.knowledge.multi_kb_search.QueryProcessor", _CountingQueryProcessor)

    shared_embedder = _FakeEmbedder()
    first_kb = _ColdSearchKB("first-cold", shared_embedder)
    second_kb = _ColdSearchKB("second-cold", shared_embedder)

    await search_multiple_kbs(
        knowledge_bases=[first_kb, second_kb],
        params=SearchParams(query="hello", top_k=5),
        limit=5,
    )

    assert process_query_calls["count"] == 1, "query pipeline must run once for the whole fan-out"
    assert shared_embedder.embed_queries_calls == 1, "query embeddings must be computed once and shared"
    for kb in (first_kb, second_kb):
        assert len(kb.search_calls) == 1
        # The per-KB search still receives the USER query — the embedding
        # bookkeeping loop must not rebind it to the last query variant.
        assert kb.search_calls[0]["query"] == "hello"
        received = kb.search_calls[0]["params"]
        assert received.precomputed_queries == ["hello", "hello rephrased"]
        assert received.precomputed_query_embeddings == {"hello": [1.0], "hello rephrased": [2.0]}


@pytest.mark.asyncio
async def test_all_kb_timeouts_raise_instead_of_empty_success() -> None:
    """Deletion test: soft-return empty when every KB times out → this fails."""

    class _TimeoutKB(_FakeKB):
        async def search(self, **_kwargs: Any) -> list[Any]:
            raise asyncio.TimeoutError()

    with pytest.raises(asyncio.TimeoutError, match="timed out"):
        await search_multiple_kbs(
            knowledge_bases=[_TimeoutKB("a"), _TimeoutKB("b")],
            params=SearchParams(query="hello", top_k=5),
            limit=5,
        )


@pytest.mark.asyncio
async def test_single_kb_search_reraises_the_original_error() -> None:
    class _StaleEmbeddingKB(_FakeKB):
        async def search(self, **_kwargs: Any) -> list[Any]:
            raise HTTPException(
                status_code=409,
                detail="Knowledge base embeddings are out of date for the selected model.",
            )

    with pytest.raises(HTTPException) as exc_info:
        await search_multiple_kbs(
            knowledge_bases=[_StaleEmbeddingKB()],
            params=SearchParams(query="hello", top_k=5),
            limit=5,
        )

    assert exc_info.value.status_code == 409
    assert "out of date" in str(exc_info.value.detail)
