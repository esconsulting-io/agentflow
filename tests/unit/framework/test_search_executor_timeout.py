"""Search timeout ladder: the per-query budget is its own, reachable layer.

A previous revision reused the outer multi-KB ``kb_search_timeout`` (120s)
for the inner per-query wait, so the inner timeout could never fire before
its parents and every slow query surfaced as the parents' generic timeout.
The per-query wait now reads ``per_query_search_timeout`` (15s), strictly
below ``default_search_timeout`` (25s) and ``kb_search_timeout`` (28s), and
raises a per-query-specific ``SearchError`` when it fires.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.knowledge.base import Document
from framework.knowledge.search_models import SearchParams, SearchType

pytestmark = [pytest.mark.unit]


class _StubVectorDB:
    """Minimal vector DB that records the asyncio.wait_for timeout it was wrapped in."""

    def __init__(self) -> None:
        self.search = AsyncMock(return_value=[])


def _build_executor() -> tuple[Any, _StubVectorDB]:
    from framework.knowledge.search_orchestrator import SearchExecutor

    kb = MagicMock()
    kb.name = "test-kb"
    kb.vector_db = _StubVectorDB()
    kb.default_title_alpha = None
    kb.default_field_alphas = None

    executor = SearchExecutor(kb)
    return executor, kb.vector_db


@pytest.mark.asyncio
async def test_execute_single_search_uses_per_query_search_timeout(monkeypatch):
    """The per-query timeout comes from ``per_query_search_timeout`` — not the outer kb_search_timeout."""
    executor, _ = _build_executor()

    captured_timeouts: list[float] = []

    real_wait_for = __import__("asyncio").wait_for

    async def _capturing_wait_for(coro, timeout):
        captured_timeouts.append(timeout)
        return await real_wait_for(coro, timeout)

    monkeypatch.setattr(
        "framework.knowledge.search_orchestrator.asyncio.wait_for",
        _capturing_wait_for,
    )

    # Override only the per_query_search_timeout key so we know the value
    # flowed from the YAML helper into asyncio.wait_for.
    def _fake_get_performance_constant(key: str, default: float = 30.0) -> float:
        if key == "per_query_search_timeout":
            return 4.0
        return float(default)

    monkeypatch.setattr(
        "framework.knowledge.search_config.get_performance_constant",
        _fake_get_performance_constant,
    )

    request = SearchParams(query="hello", top_k=5)
    await executor._execute_single_search(
        query="hello",
        query_embedding=[0.1, 0.2, 0.3],
        search_type=SearchType.HYBRID,
        top_k=5,
        request=request,
    )

    assert captured_timeouts, "wait_for was never called"
    assert captured_timeouts[0] == 4.0, (
        f"Inner per-query timeout should come from YAML per_query_search_timeout, got {captured_timeouts[0]}"
    )


@pytest.mark.asyncio
async def test_slow_per_query_search_fails_with_per_query_error(monkeypatch):
    """A slow vector-DB query times out at the per-query layer with its specific error.

    Fail-on-baseline: before the ladder fix the per-query wait reused
    ``kb_search_timeout`` (120s), so a query slower than the intended
    per-query budget sailed past it and only died later at an outer layer
    with a generic timeout message.
    """
    from framework.knowledge.exceptions import SearchError

    executor, vector_db = _build_executor()

    async def _slow_search(**_kwargs):
        await __import__("asyncio").sleep(0.3)
        return []

    vector_db.search = AsyncMock(side_effect=_slow_search)
    executor.kb.embedder.embed_queries = AsyncMock(return_value=[[0.1, 0.2, 0.3]])

    def _fake_get_performance_constant(key: str, default: float = 30.0) -> float:
        if key == "per_query_search_timeout":
            return 0.05
        return float(default)

    monkeypatch.setattr(
        "framework.knowledge.search_config.get_performance_constant",
        _fake_get_performance_constant,
    )

    with pytest.raises(SearchError, match="Per-query vector search timed out"):
        await executor.execute_searches(["hello"], SearchParams(query="hello", top_k=5))


def test_search_timeout_ladder_is_coherent():
    """Every inner budget in the YAML ladder is strictly below its parent.

    Fail-on-baseline: the old config had per-KB/per-query budgets of 120s
    inside a 30s ``KnowledgeBase.search`` ceiling — unreachable layers whose
    failures always surfaced as the generic outer timeout.
    """
    from framework.knowledge.search_config import get_search_defaults

    performance = get_search_defaults()["performance"]

    query_processing = float(performance["query_processing_llm_timeout"])
    per_query = float(performance["per_query_search_timeout"])
    reranking = float(performance["default_reranking_timeout"])
    kb_search = float(performance["default_search_timeout"])
    per_kb_fanout = float(performance["kb_search_timeout"])
    tool_outer = float(performance["retrieval_tool_timeout"])

    assert query_processing < kb_search
    assert per_query < kb_search
    assert reranking < kb_search
    assert kb_search < per_kb_fanout
    assert per_kb_fanout < tool_outer


def test_retrieval_tool_outer_timeout_resolves_from_the_ladder():
    """The tool's outer bound derives from the YAML above the per-KB budget.

    Fail-on-baseline: the old outer timeout was a hardcoded 20.0 dataclass
    default sitting BELOW the ladder's 25s/28s inner budgets, so a KB search
    in the 20-28s band always surfaced as the generic tool timeout instead of
    the layer-specific error the ladder documents.
    """
    from framework.knowledge.internals.timeout_utils import TimeoutConfig
    from framework.knowledge.search_config import get_search_defaults

    performance = get_search_defaults()["performance"]
    resolved = TimeoutConfig().get_timeout()

    assert resolved == float(performance["retrieval_tool_timeout"])
    assert resolved > float(performance["kb_search_timeout"])
    assert TimeoutConfig(search_timeout=5.0).get_timeout() == 5.0


@pytest.mark.asyncio
async def test_keyword_execute_searches_skips_embeddings(monkeypatch):
    """Keyword-only search should stay lexical and never call the embedder."""
    from framework.knowledge.search_orchestrator import SearchExecutor

    kb = MagicMock()
    kb.name = "test-kb"
    kb.default_title_alpha = None
    kb.default_field_alphas = None
    kb.embedder.embed_query = AsyncMock(side_effect=AssertionError("keyword search should not embed"))
    kb.vector_db = _StubVectorDB()
    kb.vector_db.search = AsyncMock(
        return_value=[(Document(id="doc", content="content", metadata={"source": "keyword"}), 1.0)]
    )

    executor = SearchExecutor(kb)

    results, primary_embedding = await executor.execute_searches(
        ["Billing policy", "  billing   POLICY "],
        SearchParams(query="Billing policy", search_type="keyword", enable_mmr=True),
    )

    assert len(results) == 1
    assert primary_embedding is None
    kb.embedder.embed_query.assert_not_awaited()
    kb.vector_db.search.assert_awaited_once()
    assert kb.vector_db.search.await_args.kwargs["query_embedding"] == []


async def _run_single_search(executor, request: SearchParams) -> dict[str, Any]:
    """Drive _execute_single_search once and return the kwargs passed to vector_db.search."""
    await executor._execute_single_search(
        query="hello",
        query_embedding=[0.1, 0.2, 0.3],
        search_type=SearchType.HYBRID,
        top_k=5,
        request=request,
    )
    return executor.kb.vector_db.search.await_args.kwargs


@pytest.mark.asyncio
async def test_explicit_zero_title_alpha_is_honored_not_overridden_by_kb_default():
    """An explicit ``request.title_alpha = 0.0`` must reach pgvector, not be replaced by the KB default.

    ``0.0`` is falsy, so the old ``request.title_alpha or self.kb.default_title_alpha``
    silently dropped a caller's explicit "disable title vector blending" to the
    KB default (0.1). That is an or-default on a required value.
    """
    executor, _ = _build_executor()
    executor.kb.default_title_alpha = 0.1
    executor.kb.default_field_alphas = {"summary": 0.05}

    kwargs = await _run_single_search(executor, SearchParams(query="hello", top_k=5, title_alpha=0.0))

    assert kwargs["title_alpha"] == 0.0, (
        f"Explicit title_alpha=0.0 must be passed through, got {kwargs['title_alpha']} "
        f"(the KB default 0.1 means the or-default override regressed)"
    )


@pytest.mark.asyncio
async def test_explicit_empty_field_alphas_is_honored_not_overridden_by_kb_default():
    """An explicit ``request.field_alphas = {}`` (disable all field weighting) must reach pgvector."""
    executor, _ = _build_executor()
    executor.kb.default_title_alpha = 0.1
    executor.kb.default_field_alphas = {"summary": 0.05}

    kwargs = await _run_single_search(executor, SearchParams(query="hello", top_k=5, field_alphas={}))

    assert kwargs["field_alphas"] == {}, (
        f"Explicit field_alphas={{}} must be passed through, got {kwargs['field_alphas']} "
        f"(the KB default means the or-default override regressed)"
    )


@pytest.mark.asyncio
async def test_none_alpha_params_still_fall_back_to_kb_defaults():
    """No regression: when the request leaves the alphas unset, the KB defaults are used."""
    executor, _ = _build_executor()
    executor.kb.default_title_alpha = 0.1
    executor.kb.default_field_alphas = {"summary": 0.05}

    kwargs = await _run_single_search(executor, SearchParams(query="hello", top_k=5))

    assert kwargs["title_alpha"] == 0.1
    assert kwargs["field_alphas"] == {"summary": 0.05}
