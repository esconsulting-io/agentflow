"""Multi-model retrieval overlaps provider calls without changing ranking or leaking work."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.knowledge import multi_kb_search
from framework.knowledge.base import Document
from framework.knowledge.internals import concurrency
from framework.knowledge.search_models import SearchParams
from tests.fixtures.knowledge_bases import make_knowledge_base


def _search(monkeypatch, models, rerankers, owners):
    kbs = []
    for index, model in enumerate(models):
        kb = make_knowledge_base(name=f"Knowledge {index}", reranker_model=model, reranker_top_n=1)
        kb._initialized = True
        kb._embedder = SimpleNamespace(prepare_model=AsyncMock())
        kb._reranker = rerankers.get(model)
        kbs.append(kb)
    documents = [
        Document(id=f"chunk-{index}", content=f"Evidence {index}", metadata={"kb_id": kbs[owner].id})
        for index, owner in enumerate(owners)
    ]
    monkeypatch.setattr(multi_kb_search, "get_auth_principal", lambda: None)
    monkeypatch.setattr(
        multi_kb_search,
        "search_chunks",
        AsyncMock(return_value=[("keyword", [(doc, 1.0 - index / 100) for index, doc in enumerate(documents)])]),
    )
    return multi_kb_search.search_knowledge_bases(
        kbs, SearchParams(query="policy", search_type="keyword"), limit=len(documents)
    )


async def test_rerank_models_overlap_with_a_bound_and_preserve_fused_slots(monkeypatch):
    monkeypatch.setattr(concurrency, "DEFAULT_CONCURRENCY", 2)
    started = {model: asyncio.Event() for model in ("a", "b", "c")}
    release = {model: asyncio.Event() for model in started}
    calls = []
    active = 0
    peak = 0

    class Reranker:
        def __init__(self, model):
            self.model = model

        async def rerank(self, query, documents, top_n):
            nonlocal active, peak
            calls.append((self.model, query, [doc.id for doc in documents], top_n))
            active += 1
            peak = max(peak, active)
            started[self.model].set()
            try:
                await release[self.model].wait()
                return list(reversed(documents))
            finally:
                active -= 1

    task = asyncio.create_task(
        _search(monkeypatch, ["a", "a", "b", "c", None], {m: Reranker(m) for m in started}, [0, 2, 3, 1, 2, 3, 4])
    )
    try:
        async with asyncio.timeout(5):
            await started["a"].wait()
            await started["b"].wait()
            assert not started["c"].is_set()
            release["b"].set()
            await started["c"].wait()
            release["c"].set()
            release["a"].set()
            result = await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert [doc.id for doc in result.documents] == [f"chunk-{i}" for i in (3, 4, 5, 0, 1, 2, 6)]
    assert calls == [
        ("a", "policy", ["chunk-0", "chunk-3"], 7),
        ("b", "policy", ["chunk-1", "chunk-4"], 7),
        ("c", "policy", ["chunk-2", "chunk-5"], 7),
    ]
    assert (peak, active) == (2, 0)


@pytest.mark.parametrize("cancel", [False, True], ids=["provider-failure", "caller-cancellation"])
async def test_search_settles_started_rerankers_before_returning_failure(monkeypatch, cancel):
    started = asyncio.Event()
    failed = asyncio.Event()
    release = asyncio.Event()
    settled = asyncio.Event()

    async def slow_rerank(_query, documents, top_n):
        assert top_n == 2
        started.set()
        try:
            await release.wait()
            return documents
        finally:
            settled.set()

    async def fail_rerank(_query, _documents, top_n):
        assert top_n == 2
        await started.wait()
        failed.set()
        raise ValueError("rerank provider rejected query")

    task = asyncio.create_task(
        _search(
            monkeypatch,
            ["a", "b"],
            {"a": SimpleNamespace(rerank=slow_rerank), "b": SimpleNamespace(rerank=fail_rerank)},
            [0, 1],
        )
    )
    try:
        async with asyncio.timeout(5):
            await failed.wait()
            assert not task.done()
            if cancel:
                task.cancel()
            else:
                release.set()
            with pytest.raises(asyncio.CancelledError if cancel else ValueError, match=None if cancel else "rejected"):
                await task
        assert settled.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
