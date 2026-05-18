"""Regression: SearchExecutor's per-query timeout reads from YAML config.

A previous revision hardcoded ``timeout=30.0`` in
``SearchExecutor._execute_single_search``. That capped the inner per-query
budget below the outer ``kb_search_timeout`` (default 120s) used by
``multi_kb_search``, so raising the YAML value did nothing for slow per-KB
searches. The fix wires both timeouts to the same
``get_performance_constant("kb_search_timeout")`` lookup.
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
async def test_execute_single_search_uses_yaml_kb_search_timeout(monkeypatch):
    """The per-query timeout is pulled from ``kb_search_timeout`` (not hardcoded 30s)."""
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

    # Override only the kb_search_timeout key so we know the value flowed
    # from the YAML helper into asyncio.wait_for.
    def _fake_get_performance_constant(key: str, default: float = 30.0) -> float:
        if key == "kb_search_timeout":
            return 47.0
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
    assert captured_timeouts[0] == 47.0, (
        f"Inner per-query timeout should come from YAML kb_search_timeout, "
        f"got {captured_timeouts[0]} (would have been 30.0 with the old hardcoded value)"
    )


@pytest.mark.asyncio
async def test_execute_single_search_falls_back_to_120_when_yaml_missing(monkeypatch):
    """If the YAML key is missing, the documented default of 120s is used (not 30s)."""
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

    # Simulate "no override in YAML" by returning the caller-provided default.
    def _fake_get_performance_constant(key: str, default: float = 30.0) -> float:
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

    assert captured_timeouts == [120.0], "Fallback should be the multi-KB-aligned default 120s, not 30s"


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


def test_inner_and_outer_layers_share_kb_search_timeout_yaml_key():
    """The inner SearchExecutor and the outer multi_kb_search must read the same YAML key.

    This pins the regression: the bug was the inner layer ignoring YAML config
    entirely (hardcoded 30s). The outer layer (``multi_kb_search``) already
    used ``kb_search_timeout``. The fix is wiring both to the same key.
    """
    import inspect

    from framework.knowledge import multi_kb_search, search_orchestrator

    inner_src = inspect.getsource(search_orchestrator.SearchExecutor._execute_single_search)
    outer_src = inspect.getsource(multi_kb_search._get_kb_search_timeout)

    assert 'get_performance_constant("kb_search_timeout"' in inner_src, (
        "SearchExecutor._execute_single_search must read kb_search_timeout from "
        "the YAML helper (regression: hardcoded 30.0 timeout)"
    )
    assert 'get_performance_constant("kb_search_timeout"' in outer_src, (
        "multi_kb_search._get_kb_search_timeout must read kb_search_timeout from the YAML helper"
    )
    assert "30.0" not in inner_src or "120" in inner_src, "_execute_single_search must not hardcode 30.0 anymore"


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
