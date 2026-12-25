"""A failed memory lookup must not leave its parallel provider work running."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.bundled.tools.memory import memory_tools
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.memory import memory_service
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id


@pytest.mark.parametrize("stop", ["core_storage_failed", "caller_cancelled"])
async def test_recall_stops_its_embedding_before_returning_a_failure(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    embedding_started = asyncio.Event()
    release = asyncio.Event()
    embedding_finished = asyncio.Event()
    provider_tasks: set[asyncio.Task] = set()

    async def held_embedding(*_args, **_kwargs) -> list[float]:
        task = asyncio.current_task()
        assert task is not None
        provider_tasks.add(task)
        embedding_started.set()
        try:
            await release.wait()
            return [0.1]
        finally:
            embedding_finished.set()

    async def core_lookup(*_args, **_kwargs):
        await embedding_started.wait()
        if stop == "core_storage_failed":
            raise SQLAlchemyError("core storage failed")
        await release.wait()

    database = SimpleNamespace(
        has_recallable_archival_memories=AsyncMock(return_value=True),
        recall_core_memories=core_lookup,
        recall_archival_memories=AsyncMock(),
    )
    monkeypatch.setattr(memory_service, "get_memory_store", AsyncMock(return_value=database))
    monkeypatch.setattr(
        memory_service, "resolve_memory_embedding_model", AsyncMock(return_value=DEFAULT_EMBEDDING_MODEL)
    )
    monkeypatch.setattr(memory_service, "embed_memory_query", held_embedding)
    runtime = build_tool_runtime_context(
        call_id="memory-recall-lifecycle",
        user_id=canonical_test_user_id("memory-recall-lifecycle"),
        request_context=RuntimeContext(memory_enabled=True, memory_policy=MemoryPolicy()),
    )
    consumer = asyncio.create_task(memory_tools.recall_memory("BLUEHERON", runtime=runtime))
    try:
        await asyncio.wait_for(embedding_started.wait(), timeout=2)
        if stop == "core_storage_failed":
            with pytest.raises(ToolError) as failed:
                await consumer
            assert failed.value.error_type == "STORAGE_UNAVAILABLE"
        else:
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer
        assert embedding_finished.is_set(), "Recall failed while its paid embedding request was still running"
        assert all(task.done() for task in provider_tasks)
    finally:
        release.set()
        consumer.cancel()
        await asyncio.gather(consumer, *provider_tasks, return_exceptions=True)
