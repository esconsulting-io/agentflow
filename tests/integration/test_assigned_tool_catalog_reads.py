"""The agent's assigned-tool list is one bounded read that reflects fresh overrides and availability."""

from datetime import UTC, datetime
import os
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, text

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.app.asgi import app
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.database.migration_models import Agent, AgentTools, ToolModel
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def _seed(monkeypatch, size: int) -> tuple[str, list]:
    """An agent with ``size`` assigned tools plus one opted-out and one unavailable assignment."""
    db = await get_database()
    agent_id = str(uuid4())
    tool_ids = [uuid4() for _ in range(size + 2)]
    names = [f"assigned_read_{agent_id[:8]}_{index}" for index in range(size + 2)]
    for tool_id, name in zip(tool_ids, names, strict=True):
        tool = Tool(name=name, description="Read fixture", func=lambda: None)
        tool._id = str(tool_id)
        monkeypatch.setitem(tool_registry._tools_by_name, name, tool)
        monkeypatch.setitem(tool_registry._tools_by_id, str(tool_id), tool)
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"AssignedReader{agent_id[:8]}", is_system_agent=False))
        session.add_all(
            [
                ToolModel(
                    is_public=True,
                    id=tool_id,
                    name=name,
                    description="Read fixture",
                    source="system",
                    configuration={"require_approval": True, "approval_timeout": 120},
                    available=index != size + 1,
                )
                for index, (tool_id, name) in enumerate(zip(tool_ids, names, strict=True))
            ]
        )
        await session.flush()
        session.add_all(
            [
                AgentTools(
                    agent_id=agent_id, tool_id=tool_id, config={"require_approval": False, "execution_timeout": 42}
                )
                for tool_id in tool_ids[:size]
            ]
        )
        session.add(AgentTools(agent_id=agent_id, tool_id=tool_ids[size], archived_at=datetime.now(UTC)))
        session.add(AgentTools(agent_id=agent_id, tool_id=tool_ids[size + 1]))
        await session.commit()
    return agent_id, tool_ids


async def test_assigned_tool_list_is_one_bounded_read_with_fresh_overrides(
    app_dependency_overrides, monkeypatch
) -> None:
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    admin = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        tenant_name=os.environ["TENANT"],
        token_scopes=["agentflow:admin"],
    )
    app_dependency_overrides[get_current_user] = lambda: admin

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("The assigned-tool list built an execution graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    seeded = [await _seed(monkeypatch, size) for size in (1, 50)]
    engine = (await get_database()).engine.sync_engine
    statements: list[str] = []
    checkouts: list[int] = []

    def query(_conn, _cursor, sql, *_args):
        statements.append(sql)

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            async def read(agent_id: str, **params) -> tuple[list[dict], int]:
                statements.clear()
                checkouts.clear()
                response = await client.get(f"/api/v1/agents/{agent_id}/tools", params=params)
                assert response.status_code == 200, response.text
                assert len(checkouts) == 1
                return response.json(), len(statements)

            counts = []
            for (agent_id, tool_ids), size in zip(seeded, (1, 50), strict=True):
                listed, count = await read(agent_id)
                counts.append(count)
                assert {item["id"] for item in listed} == {str(tool_id) for tool_id in tool_ids[:size]}
                overridden = next(item for item in listed if item["id"] == str(tool_ids[0]))
                assert overridden["approval_required"] is True
                assert overridden["assignment"]["approval_required"] is False
                assert overridden["assignment"]["execution_timeout"] == 42.0
                with_unavailable, _ = await read(agent_id, include_unavailable="true")
                assert {item["id"] for item in with_unavailable} == {
                    str(tool_id) for tool_id in [*tool_ids[:size], tool_ids[size + 1]]
                }
            assert counts[0] == counts[1]

            agent_id, tool_ids = seeded[0]
            async with (await get_database()).async_session_factory() as session:
                await session.execute(
                    text(
                        "UPDATE agent_tools SET config=CAST(:config AS jsonb) WHERE agent_id=:agent AND tool_id=:tool"
                    ),
                    {
                        "agent": agent_id,
                        "tool": tool_ids[0],
                        "config": '{"require_approval":true,"approval_timeout":180}',
                    },
                )
                await session.commit()
            [fresh], _ = await read(agent_id)
            assert (fresh["assignment"]["approval_required"], fresh["assignment"]["approval_timeout"]) == (True, 180)
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        async with (await get_database()).async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [agent_id for agent_id, _ in seeded]}
            )
            await session.execute(
                text("DELETE FROM tools WHERE id = ANY(:ids)"),
                {"ids": [tool_id for _, ids in seeded for tool_id in ids]},
            )
            await session.commit()
        await close_database()
        set_current_tenant(None)


async def test_unloadable_assignment_reports_only_its_current_revision(processing_tenant):
    from types import SimpleNamespace

    from agentflow_core.tools.tool_service import ToolService

    db = await get_database()
    tool_id = uuid4()
    name = f"broken_{tool_id.hex}"
    async with db.async_session_factory() as session:
        session.add(
            ToolModel(
                is_public=True, id=tool_id, name=name, source="custom", configuration={"custom_api": {}}, available=True
            )
        )
        await session.commit()
    agent = SimpleNamespace(name="FixtureAgent")
    assert await AgentFactory._resolve_assignment_tools(agent, [name]) == []
    assert agent._unloadable_tool_count == 1
    (old,) = await ToolService.list_tools_by_names([name])
    async with db.async_session_factory() as session:
        (row,) = await ToolService.list_catalog_metadata(include_unavailable=True, session=session, name=name)
        assert row.available and row.runtime_issue == "tool_unloadable"
        await session.execute(
            text("UPDATE tools SET extra_metadata = jsonb_build_object('version', 2) WHERE id=:id"), {"id": tool_id}
        )
        await session.commit()
    old.metadata.pop("runtime_load_failed_revision")
    await ToolService.record_runtime_load_results([(old, True)])
    async with db.async_session_factory() as session:
        (row,) = await ToolService.list_catalog_metadata(include_unavailable=True, session=session, name=name)
        assert row.revision == 2 and row.runtime_issue is None
