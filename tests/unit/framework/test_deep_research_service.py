"""Research orchestration owns its in-flight provider work, including interrupted rounds."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.services import ServiceRegistry, deep_research_service as research
from framework.tools.progress import ToolProgress
from tools.research.deep_research import deep_research


@pytest.mark.parametrize(
    ("interruption", "through_tool"),
    [("consumer_cancelled", False), ("consumer_closed", False), ("provider_failed", False), ("consumer_closed", True)],
)
async def test_interrupted_round_cancels_and_awaits_all_search_requests(
    monkeypatch: pytest.MonkeyPatch, interruption: str, through_tool: bool
) -> None:
    queries = ["one", "two", "three"]
    started: set[str] = set()
    finished: set[str] = set()
    all_started = asyncio.Event()
    release = asyncio.Event()
    provider_tasks: set[asyncio.Task] = set()
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"queries": queries})))]
    )
    llm = SimpleNamespace(create_chat_completion=AsyncMock(return_value=response))
    monkeypatch.setitem(ServiceRegistry.all(), "llm_service", llm)
    monkeypatch.setattr(research, "require_search_web_configured", AsyncMock())

    async def held_search(*, query: str, num_results: int) -> dict:
        task = asyncio.current_task()
        assert task is not None
        provider_tasks.add(task)
        started.add(query)
        if started == set(queries):
            all_started.set()
        try:
            await all_started.wait()
            if interruption == "provider_failed" and query == "one":
                raise RuntimeError("provider transport failed")
            if interruption == "consumer_closed" and query == "one":
                return {"results": []}
            await release.wait()
            return {"results": []}
        finally:
            finished.add(query)

    monkeypatch.setattr(research, "search_web_text", held_search)

    stream = (
        deep_research("question", max_iterations=1, sources_per_query=1)
        if through_tool
        else research.run_deep_research("question", max_iterations=1, sources_per_query=1)
    )

    async def consume() -> None:
        async for progress in stream:
            if (
                interruption == "consumer_closed"
                and isinstance(progress, ToolProgress)
                and progress.phase == "search_result_received"
            ):
                return

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(all_started.wait(), timeout=2)
        if interruption == "consumer_cancelled":
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer
        elif interruption == "provider_failed":
            with pytest.raises(RuntimeError, match="provider transport failed"):
                await consumer
        else:
            await consumer
            await stream.aclose()
        assert finished == set(queries), "Research ended while its provider requests were still running"
        assert all(task.done() for task in provider_tasks)
    finally:
        consumer.cancel()
        release.set()
        await asyncio.gather(consumer, *provider_tasks, return_exceptions=True)
        await stream.aclose()
