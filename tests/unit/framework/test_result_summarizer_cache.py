from __future__ import annotations

import pytest

from framework.tools import result_summarizers


@pytest.mark.asyncio
async def test_cache_large_result_initializes_artifact_summarizers(monkeypatch):
    calls: list[bool] = []

    monkeypatch.setattr(
        result_summarizers,
        "ensure_artifact_result_summarizers_initialized",
        lambda: calls.append(True),
    )

    result = await result_summarizers.cache_large_result(
        result={"records": []},
        tool_name="not_registered",
        conversation_id="conv_1",
    )

    assert result is None
    assert calls == [True]


@pytest.mark.asyncio
async def test_cache_large_result_is_best_effort_when_store_fails(monkeypatch):
    class _FailingCache:
        async def store(self, *_args, **_kwargs):
            raise RuntimeError("cache unavailable")

    def _summarize(result: dict) -> dict:
        return {"total": len(result["items"])}

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    monkeypatch.setattr(result_summarizers, "get_result_cache", lambda: _FailingCache())
    result_summarizers._REGISTRY["cache_failure_fixture"] = result_summarizers._CacheConfig(
        _summarize,
        "items",
        cache_threshold=result_summarizers.ALWAYS_CACHE,
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1, 2, 3]},
            tool_name="cache_failure_fixture",
            conversation_id="conv_1",
        )
    finally:
        result_summarizers._REGISTRY.pop("cache_failure_fixture", None)

    assert result is None


@pytest.mark.asyncio
async def test_cache_large_result_is_best_effort_when_summarizer_fails(monkeypatch):
    def _summarize(_result: dict) -> dict:
        raise ValueError("bad summary")

    monkeypatch.setattr(result_summarizers, "ensure_artifact_result_summarizers_initialized", lambda: None)
    result_summarizers._REGISTRY["summary_failure_fixture"] = result_summarizers._CacheConfig(
        _summarize,
        "items",
        cache_threshold=result_summarizers.ALWAYS_CACHE,
    )

    try:
        result = await result_summarizers.cache_large_result(
            result={"items": [1]},
            tool_name="summary_failure_fixture",
            conversation_id="conv_1",
        )
    finally:
        result_summarizers._REGISTRY.pop("summary_failure_fixture", None)

    assert result is None
