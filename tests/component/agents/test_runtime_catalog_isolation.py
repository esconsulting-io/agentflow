"""Run catalog changes cannot grant siblings access through a shared definition memo."""

import asyncio
from unittest.mock import AsyncMock

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.sub_agent import SubAgent


async def test_run_child_registration_is_private_while_configured_loads_stay_coalesced(monkeypatch):
    prototype = Agent(name="CatalogParent")
    prototype._db_agent_id = "catalog-parent"
    prototype.register_sub_agent_id("shared-child")
    shared = SubAgent(name="SharedChild")
    private = SubAgent(name="PrivateChild")
    started, release = asyncio.Event(), asyncio.Event()
    loaded = []

    async def load(identity, **_kwargs):
        loaded.append(identity)
        if identity == "shared-child":
            started.set()
            await release.wait()
            return shared
        assert identity == "private-child"
        return private

    monkeypatch.setattr("agentflow_core.tools.run_tool_catalog.load_run_tool_catalog", AsyncMock(return_value={}))
    monkeypatch.setattr("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", load)
    first, second = await asyncio.gather(prototype.with_runtime_tool_catalog(), prototype.with_runtime_tool_catalog())
    shared_loads = [asyncio.create_task(run.get_sub_agent("shared-child")) for run in (first, second)]
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        release.set()
        assert await asyncio.wait_for(asyncio.gather(*shared_loads), timeout=2) == [shared, shared]
        assert loaded == ["shared-child"]
        first.register_sub_agent_id("private-child")
        assert await first.get_sub_agent("private-child") is private
        assert first.list_sub_agent_ids() == ["shared-child", "private-child"]
        assert prototype.list_sub_agent_ids() == second.list_sub_agent_ids() == ["shared-child"]
        assert await second.get_sub_agent("private-child") is None
        assert await prototype.get_sub_agent("private-child") is None
        assert loaded == ["shared-child", "private-child"]
    finally:
        release.set()
        for task in shared_loads:
            task.cancel()
        await asyncio.gather(*shared_loads, return_exceptions=True)
