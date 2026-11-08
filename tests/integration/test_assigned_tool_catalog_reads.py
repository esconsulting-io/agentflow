"""Assigned tool reads preserve fresh policies and ownership without runtime graphs."""

from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import event, text

from app.endpoints import management, subagents
from framework.agents.agent_factory import AgentFactory
from framework.agents.sub_agent import SubAgent
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import Agent, AgentSubagents, AgentTools, ToolModel
from framework.registry import tool_registry
from framework.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("size", [1, 50])
async def test_assigned_catalog_reads_preserve_policy_and_visibility(processing_tenant, monkeypatch, size):
    db = await get_database()
    parent, child, inherited, outsider = [str(uuid4()) for _ in range(4)]
    tool_ids = [uuid4() for _ in range(size + 4)]
    names = [f"assigned_read_{parent[:8]}_{index}" for index in range(size + 4)]
    inherited_name = f"InheritedRead{parent[:8]}"

    class InheritedWorker(SubAgent):
        _inherit_parent_tools = True

    monkeypatch.setitem(AgentFactory._implementations, inherited_name, InheritedWorker)
    for tool_id, name in zip(tool_ids, names, strict=True):
        tool = Tool(name=name, description="Read fixture", func=lambda: None)
        tool._id = str(tool_id)
        monkeypatch.setitem(tool_registry._tools_by_name, name, tool)
        monkeypatch.setitem(tool_registry._tools_by_id, str(tool_id), tool)
    user = authenticated_principal_fixture(
        user_id="assigned-reader", tenant_name=get_current_tenant(), token_scopes=("agentflow:admin",)
    )
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=parent, name=f"AssignedParent{parent[:8]}", is_system_agent=False),
                Agent(id=child, name=f"AssignedChild{parent[:8]}", is_system_agent=False),
                Agent(id=inherited, name=inherited_name, is_system_agent=True),
                Agent(id=outsider, name=f"AssignedOutsider{parent[:8]}", is_system_agent=False),
            ]
        )
        session.add_all(
            [
                ToolModel(
                    id=id,
                    name=name,
                    description="Read fixture",
                    source="system",
                    configuration={"require_approval": True, "approval_timeout": 120},
                )
                for id, name in zip(tool_ids, names, strict=True)
            ]
        )
        await session.flush()
        session.add_all([AgentSubagents(parent_id=parent, child_id=id) for id in (child, inherited)])
        session.add_all(
            [
                AgentTools(agent_id=parent, tool_id=id, config={"require_approval": False, "execution_timeout": 42})
                for id in tool_ids[:size]
            ]
        )
        session.add(
            AgentTools(agent_id=parent, tool_id=tool_ids[size], is_active=False, config={"require_approval": True})
        )
        session.add(AgentTools(agent_id=parent, tool_id=tool_ids[size + 1], config={"require_approval": "invalid"}))
        session.add(AgentTools(agent_id=parent, tool_id=tool_ids[size + 2]))
        await session.flush()
        await session.execute(text("UPDATE tools SET is_active=false WHERE id=:id"), {"id": tool_ids[size + 2]})
        session.add_all(
            [
                AgentTools(agent_id=id, tool_id=tool_ids[0], config={"require_approval": True, "approval_timeout": 90})
                for id in (child, inherited)
            ]
        )
        session.add(AgentTools(agent_id=child, tool_id=tool_ids[-1]))
        await session.commit()

    async def forbidden(*args, **kwargs):
        raise AssertionError("Assigned-tool GET constructed an execution graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    monkeypatch.setattr(management, "get_agent_by_id", forbidden)
    engine = db.engine.sync_engine
    statements, checkouts = [], []

    def query(_conn, _cursor, sql, *_args):
        statements.append(sql)

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:

        async def measure(call, expected_sql):
            statements.clear()
            checkouts.clear()
            result = await call()
            assert len(statements) == expected_sql
            assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
            assert len(checkouts) == 1
            assert engine.pool.checkedout() == 0
            return result

        tools = await measure(lambda: management.list_tools(id=parent, current_user=user), 3)
        assert {item.id for item in tools} == {str(id) for id in tool_ids[:size]}
        assert all(not item.requires_approval and item.execution_timeout == 42 for item in tools)
        assert all(
            [(agent.id, agent.name) for agent in item.agents] == [(parent, f"AssignedParent{parent[:8]}")]
            for item in tools
        )
        detail = await measure(lambda: management.get_tool_info(id=parent, tool_identifier=str(tool_ids[0])), 4)
        assert detail.model_dump() == next(item.model_dump() for item in tools if item.id == str(tool_ids[0]))
        with pytest.raises(HTTPException) as malformed:
            await management.list_tools(id=parent, include_disabled=True, current_user=user)
        assert malformed.value.status_code == 500
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_tools SET config='{}',is_active=false WHERE agent_id=:agent AND tool_id=:tool"),
                {"agent": parent, "tool": tool_ids[size + 1]},
            )
            await session.commit()
        disabled = await measure(lambda: management.list_tools(id=parent, include_disabled=True, current_user=user), 3)
        by_id = {item.id: item for item in disabled}
        assert set(by_id) == {str(id) for id in tool_ids[: size + 3]}
        assert not by_id[str(tool_ids[size])].enabled and by_id[str(tool_ids[size])].requires_approval
        assert by_id[str(tool_ids[size])].agents == []
        assert not by_id[str(tool_ids[size + 1])].runtime_available
        assert not by_id[str(tool_ids[size + 2])].enabled
        for lookup in (child, f"AssignedChild{parent[:8]}"):
            children = await measure(
                lambda lookup=lookup: subagents.list_subagent_tools(id=parent, subagent_id=lookup, current_user=user), 3
            )
            assert {item["id"] for item in children} == {str(tool_ids[0]), str(tool_ids[-1])}
        for lookup in (inherited, inherited_name):
            inherited_tools = await measure(
                lambda lookup=lookup: subagents.list_subagent_tools(id=parent, subagent_id=lookup, current_user=user), 3
            )
            assert [item["id"] for item in inherited_tools] == [str(tool_ids[0])]
        inherited_read = await management._read_tool_catalogs(parent, include_resource_graph=False, child_id=inherited)
        entries, assignments = inherited_read.entries, inherited_read.assignments
        parent_manager = await management._materialize_tool_catalog(entries[parent], assignments[parent])
        child_read = await management._read_tool_catalogs(parent, include_resource_graph=False, child_id=child)
        child_entries, child_assignments = child_read.entries, child_read.assignments
        child_manager = await management._materialize_tool_catalog(child_entries[child], child_assignments[child])
        assert parent_manager.get_effective_approval_config(names[0]) is None
        assert child_manager.get_effective_approval_config(names[0]).timeout_seconds == 90
        for lookup in (child, f"AssignedChild{parent[:8]}"):
            available = await measure(
                lambda lookup=lookup: subagents.get_available_tools(id=parent, subagent_id=lookup, current_user=user), 3
            )
            assert available["total"] == size and available["assigned_count"] == 1
            assert available["scope"] == "parent_agent"
            assert {item["id"] for item in available["tools"]} == {str(id) for id in tool_ids[:size]}
            with pytest.raises(HTTPException) as error:
                await subagents.list_subagent_tools(id=outsider, subagent_id=lookup, current_user=user)
            assert error.value.status_code == 404
        # Names and IDs share route syntax, not the assignment-map namespace.
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agents SET name=:name WHERE id=:child"), {"name": parent, "child": child}
            )
            await session.commit()
        colliding_child = await measure(
            lambda: subagents.list_subagent_tools(id=parent, subagent_id=parent, current_user=user), 3
        )
        assert {item["id"] for item in colliding_child} == {str(tool_ids[0]), str(tool_ids[-1])}
        colliding_available = await measure(
            lambda: subagents.get_available_tools(id=parent, subagent_id=parent, current_user=user), 3
        )
        assert colliding_available["total"] == size and colliding_available["assigned_count"] == 1
        assert {item["id"] for item in colliding_available["tools"]} == {str(id) for id in tool_ids[:size]}
        with pytest.raises(HTTPException) as error:
            await management.get_tool_info(id=parent, tool_identifier=str(tool_ids[-1]))
        assert error.value.status_code == 404
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_tools SET config=CAST(:config AS jsonb) WHERE agent_id=:agent AND tool_id=:tool"),
                {"agent": parent, "tool": tool_ids[0], "config": '{"require_approval":true,"approval_timeout":180}'},
            )
            await session.commit()
        fresh = await management.get_tool_info(id=parent, tool_identifier=str(tool_ids[0]))
        assert fresh.requires_approval
        fresh_read = await management._read_tool_catalogs(parent, include_resource_graph=False)
        fresh_entries, fresh_assignments = fresh_read.entries, fresh_read.assignments
        fresh_manager = await management._materialize_tool_catalog(fresh_entries[parent], fresh_assignments[parent])
        assert fresh_manager.get_effective_approval_config(names[0]).timeout_seconds == 180
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_tools SET is_active=false WHERE agent_id=:agent AND tool_id=:tool"),
                {"agent": parent, "tool": tool_ids[0]},
            )
            await session.commit()
        fresh_tools = await management.list_tools(id=parent, current_user=user)
        assert {item.id for item in fresh_tools} == {str(id) for id in tool_ids[1:size]}
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [parent, child, inherited, outsider]}
            )
            await session.execute(text("DELETE FROM tools WHERE id = ANY(:ids)"), {"ids": tool_ids})
            await session.commit()
