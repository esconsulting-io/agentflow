"""Database-backed contract tests for authoritative agent-tool assignments."""

from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, ToolModel
from framework.database.postgresql import PostgreSQLDatabase
from framework.registry import TenantToolState, tool_registry
from framework.services.customer_toolkit_service import _deactivate_tool, _reactivate_tool
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE
from framework.tools.tool import Tool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def _make_database() -> PostgreSQLDatabase:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    return database


async def _assignment(database: PostgreSQLDatabase, agent_id: str, tool_name: str) -> tuple[bool, str] | None:
    async with database.async_session_factory() as session:
        row = (
            await session.execute(
                text("""
                    SELECT is_active, assignment_source
                    FROM agent_tools
                    WHERE agent_id = :agent_id AND tool_name = :tool_name
                """),
                {"agent_id": agent_id, "tool_name": tool_name},
            )
        ).first()
    return (bool(row.is_active), str(row.assignment_source)) if row is not None else None


async def test_user_add_and_remove_override_seed_default_through_later_convergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"assignment-authority-{suffix}"
    agent_name = f"AssignmentAuthority{suffix}"
    tool_name = f"assignment_authority_tool_{suffix}"
    runtime_tool = Tool(name=tool_name, description="Assignment authority probe", func=lambda: {"ok": True})
    state = TenantToolState()

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        await session.commit()

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )

    with tool_registry._lock:
        original_tools = dict(tool_registry._tools_by_name)
        original_ids = dict(tool_registry._tools_by_id)
        original_targets = {name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()}
        original_role_targets = {
            name: set(targets) for name, targets in tool_registry._decorator_declared_role_targets.items()
        }
        tool_registry._tools_by_name = {tool_name: runtime_tool}
        tool_registry._tools_by_id = {runtime_tool.id: runtime_tool}
        tool_registry._decorator_declared_targets.clear()
        tool_registry._decorator_declared_targets[tool_name] = {agent_name}
        tool_registry._decorator_declared_role_targets.clear()

    try:
        await state.sync_decorator_targets_to_db(database)
        assert await _assignment(database, agent_id, tool_name) == (True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)

        await database.unassign_tool_from_agent(agent_id, tool_name)
        assert await _assignment(database, agent_id, tool_name) == (False, USER_ASSIGNMENT_SOURCE)
        await state.sync_decorator_targets_to_db(database)
        assert await _assignment(database, agent_id, tool_name) == (False, USER_ASSIGNMENT_SOURCE)

        await database.assign_tool_to_agent(agent_id, tool_name)
        assert await _assignment(database, agent_id, tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        await state.sync_decorator_targets_to_db(database)
        assert await _assignment(database, agent_id, tool_name) == (True, USER_ASSIGNMENT_SOURCE)
    finally:
        with tool_registry._lock:
            tool_registry._tools_by_name = original_tools
            tool_registry._tools_by_id = original_ids
            tool_registry._decorator_declared_targets.clear()
            tool_registry._decorator_declared_targets.update(original_targets)
            tool_registry._decorator_declared_role_targets.clear()
            tool_registry._decorator_declared_role_targets.update(original_role_targets)
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE name = :tool_name"), {"tool_name": tool_name})
            await session.commit()
        await database.close()


async def test_user_snapshot_blocks_future_defaults_but_unmodified_agent_receives_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = await _make_database()
    suffix = uuid4().hex
    empty_agent_id = f"assignment-empty-{suffix}"
    empty_agent_name = f"AssignmentEmpty{suffix}"
    partial_agent_id = f"assignment-partial-{suffix}"
    partial_agent_name = f"AssignmentPartial{suffix}"
    full_agent_id = f"assignment-full-{suffix}"
    full_agent_name = f"AssignmentFull{suffix}"
    control_agent_id = f"assignment-control-{suffix}"
    control_agent_name = f"AssignmentControl{suffix}"
    selected_tool_name = f"assignment_selected_{suffix}"
    omitted_tool_name = f"assignment_omitted_{suffix}"
    future_tool_name = f"assignment_future_{suffix}"
    future_tool = Tool(name=future_tool_name, description="Future default probe", func=lambda: {"ok": True})
    state = TenantToolState()

    async with database.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=empty_agent_id, name=empty_agent_name, is_system_agent=False),
                Agent(id=partial_agent_id, name=partial_agent_name, is_system_agent=False),
                Agent(id=full_agent_id, name=full_agent_name, is_system_agent=False),
                Agent(id=control_agent_id, name=control_agent_name, is_system_agent=False),
                ToolModel(
                    id=uuid4(),
                    name=selected_tool_name,
                    description="Selected snapshot probe",
                    is_system_tool=False,
                    is_active=True,
                ),
                ToolModel(
                    id=uuid4(),
                    name=omitted_tool_name,
                    description="Omitted snapshot probe",
                    is_system_tool=False,
                    is_active=True,
                ),
            ]
        )
        await session.commit()

    await database.replace_agent_tool_assignments(empty_agent_id, [])
    await database.replace_agent_tool_assignments(partial_agent_id, [selected_tool_name])
    await database.replace_agent_tool_assignments(full_agent_id, [selected_tool_name, omitted_tool_name])

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )

    with tool_registry._lock:
        original_tools = dict(tool_registry._tools_by_name)
        original_ids = dict(tool_registry._tools_by_id)
        original_targets = {name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()}
        original_role_targets = {
            name: set(targets) for name, targets in tool_registry._decorator_declared_role_targets.items()
        }
        tool_registry._tools_by_name = {future_tool_name: future_tool}
        tool_registry._tools_by_id = {future_tool.id: future_tool}
        tool_registry._decorator_declared_targets.clear()
        tool_registry._decorator_declared_targets[future_tool_name] = {
            empty_agent_name,
            partial_agent_name,
            full_agent_name,
            control_agent_name,
        }
        tool_registry._decorator_declared_role_targets.clear()

    try:
        await state.sync_decorator_targets_to_db(database)

        assert await _assignment(database, empty_agent_id, future_tool_name) is None
        assert await _assignment(database, partial_agent_id, future_tool_name) is None
        assert await _assignment(database, full_agent_id, future_tool_name) is None
        assert await _assignment(database, control_agent_id, future_tool_name) == (
            True,
            SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
        )
    finally:
        with tool_registry._lock:
            tool_registry._tools_by_name = original_tools
            tool_registry._tools_by_id = original_ids
            tool_registry._decorator_declared_targets.clear()
            tool_registry._decorator_declared_targets.update(original_targets)
            tool_registry._decorator_declared_role_targets.clear()
            tool_registry._decorator_declared_role_targets.update(original_role_targets)
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(CAST(:agent_ids AS text[]))"),
                {"agent_ids": [empty_agent_id, partial_agent_id, full_agent_id, control_agent_id]},
            )
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [selected_tool_name, omitted_tool_name, future_tool_name]},
            )
            await session.commit()
        await database.close()


async def test_global_tool_delete_and_reactivate_preserve_default_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"assignment-global-delete-{suffix}"
    agent_name = f"AssignmentGlobalDelete{suffix}"
    customer_tool_id = uuid4()
    customer_tool_name = f"assignment_customer_{suffix}"
    future_tool_name = f"assignment_future_after_delete_{suffix}"
    future_tool = Tool(name=future_tool_name, description="Future default probe", func=lambda: {"ok": True})
    state = TenantToolState()

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        session.add(
            ToolModel(
                id=customer_tool_id,
                name=customer_tool_name,
                description="Customer tool provenance probe",
                is_system_tool=False,
                is_active=True,
            )
        )
        await session.flush()
        await session.execute(
            text("""
                INSERT INTO agent_tools (
                    agent_id, tool_name, config, is_active, assignment_source
                )
                VALUES (
                    :agent_id, :tool_name, '{}'::jsonb, true, :assignment_source
                )
            """),
            {
                "agent_id": agent_id,
                "tool_name": customer_tool_name,
                "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
            },
        )
        await session.commit()

    async with database.async_session_factory() as session:
        await _deactivate_tool(session, str(customer_tool_id), customer_tool_name)
        await session.commit()
    assert await _assignment(database, agent_id, customer_tool_name) == (
        False,
        SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    )

    async with database.async_session_factory() as session:
        await _reactivate_tool(session, str(customer_tool_id), customer_tool_name, [agent_id])
        await session.commit()
    assert await _assignment(database, agent_id, customer_tool_name) == (
        True,
        SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    )

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )

    with tool_registry._lock:
        original_tools = dict(tool_registry._tools_by_name)
        original_ids = dict(tool_registry._tools_by_id)
        original_targets = {name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()}
        original_role_targets = {
            name: set(targets) for name, targets in tool_registry._decorator_declared_role_targets.items()
        }
        tool_registry._tools_by_name = {future_tool_name: future_tool}
        tool_registry._tools_by_id = {future_tool.id: future_tool}
        tool_registry._decorator_declared_targets.clear()
        tool_registry._decorator_declared_targets[future_tool_name] = {agent_name}
        tool_registry._decorator_declared_role_targets.clear()

    try:
        await state.sync_decorator_targets_to_db(database)
        assert await _assignment(database, agent_id, future_tool_name) == (
            True,
            SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
        )
    finally:
        with tool_registry._lock:
            tool_registry._tools_by_name = original_tools
            tool_registry._tools_by_id = original_ids
            tool_registry._decorator_declared_targets.clear()
            tool_registry._decorator_declared_targets.update(original_targets)
            tool_registry._decorator_declared_role_targets.clear()
            tool_registry._decorator_declared_role_targets.update(original_role_targets)
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [customer_tool_name, future_tool_name]},
            )
            await session.commit()
        await database.close()


async def test_exact_empty_selection_and_invalid_names_are_atomic() -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"assignment-replace-{suffix}"
    active_tool_name = f"assignment_active_{suffix}"
    other_tool_name = f"assignment_other_{suffix}"
    inactive_tool_name = f"assignment_inactive_{suffix}"
    missing_tool_name = f"assignment_missing_{suffix}"

    try:
        async with database.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=f"AssignmentReplace{suffix}", is_system_agent=False))
            session.add_all(
                [
                    ToolModel(
                        id=uuid4(),
                        name=active_tool_name,
                        description="active assignment probe",
                        is_system_tool=False,
                        is_active=True,
                    ),
                    ToolModel(
                        id=uuid4(),
                        name=other_tool_name,
                        description="other assignment probe",
                        is_system_tool=False,
                        is_active=True,
                    ),
                    ToolModel(
                        id=uuid4(),
                        name=inactive_tool_name,
                        description="inactive assignment probe",
                        is_system_tool=False,
                        is_active=False,
                    ),
                ]
            )
            await session.commit()

        await database.replace_agent_tool_assignments(agent_id, [])
        assert await _assignment(database, agent_id, active_tool_name) == (False, USER_ASSIGNMENT_SOURCE)
        assert await _assignment(database, agent_id, other_tool_name) == (False, USER_ASSIGNMENT_SOURCE)

        await database.replace_agent_tool_assignments(agent_id, [active_tool_name])
        assert await _assignment(database, agent_id, active_tool_name) == (True, USER_ASSIGNMENT_SOURCE)

        with pytest.raises(ValueError, match="Duplicate tool assignment name"):
            await database.replace_agent_tool_assignments(agent_id, [active_tool_name, active_tool_name])
        assert await _assignment(database, agent_id, active_tool_name) == (True, USER_ASSIGNMENT_SOURCE)

        for invalid_name in (missing_tool_name, inactive_tool_name):
            with pytest.raises(ValueError, match="not found or inactive"):
                await database.replace_agent_tool_assignments(agent_id, [active_tool_name, invalid_name])
            assert await _assignment(database, agent_id, active_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
            assert await _assignment(database, agent_id, invalid_name) is None

            with pytest.raises(ValueError, match="active tool or agent not found"):
                await database.assign_tool_to_agent(agent_id, invalid_name)
            assert await _assignment(database, agent_id, invalid_name) is None

        async with database.async_session_factory() as session:
            with pytest.raises(IntegrityError):
                await session.execute(
                    text("""
                        INSERT INTO agent_tools (
                            agent_id, tool_name, config, is_active, assignment_source
                        )
                        VALUES (:agent_id, :tool_name, '{}'::jsonb, true, 'user')
                    """),
                    {"agent_id": agent_id, "tool_name": missing_tool_name},
                )
                await session.commit()
            await session.rollback()
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [active_tool_name, other_tool_name, inactive_tool_name]},
            )
            await session.commit()
        await database.close()
