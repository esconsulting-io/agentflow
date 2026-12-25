import asyncio
from uuid import UUID

import pytest
import sqlalchemy as sa

from agentflow_core.agents import agent_factory
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.batch.job_store import run_with_processing_lease, run_with_provider_poll_lease
from agentflow_core.database.connection import get_async_session
from tests.fixtures.batch_jobs import make_batch_job_ownership, make_provider_poll_ownership

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.mark.parametrize("owner", ["agent_tree", "processing_lease", "provider_poll_lease"])
async def test_repeated_cancellation_finishes_owned_database_cleanup(source_kb, monkeypatch, owner):
    kb, _ = source_kb
    started, cleaning, release = (asyncio.Event() for _ in range(3))

    async def work():
        async with get_async_session() as session:
            await session.execute(sa.text("SELECT 1"))
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                await session.execute(
                    sa.text("UPDATE knowledge_bases SET description = :description WHERE id = :id"),
                    {"id": UUID(kb.id), "description": "Owned cleanup completed"},
                )
                await session.commit()

    if owner == "agent_tree":

        async def build_step():
            # The agent build's first step (its database lookup) runs the owned child work instead.
            return await work()

        monkeypatch.setattr(agent_factory, "get_database", build_step)
        operation = AgentFactory.create_from_db("cleanup-probe")
    elif owner == "processing_lease":
        operation = run_with_processing_lease(work(), make_batch_job_ownership("cleanup-probe"), interval_seconds=3600)
    else:
        operation = run_with_provider_poll_lease(
            work(), make_provider_poll_ownership("cleanup-probe"), interval_seconds=3600
        )
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        await asyncio.wait_for(cleaning.wait(), timeout=5)
        task.cancel()
        for _ in range(8):
            await asyncio.sleep(0)
        assert not task.done(), "The owner returned while its child was still cleaning up"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        async with get_async_session() as session:
            description = await session.scalar(
                sa.text("SELECT description FROM knowledge_bases WHERE id = :id"), {"id": UUID(kb.id)}
            )
        assert description == "Owned cleanup completed"
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
