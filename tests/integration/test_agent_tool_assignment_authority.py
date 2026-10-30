"""Database-backed contract tests for authoritative agent-tool assignments."""

from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, ArtifactModel, ToolModel
from framework.database.postgresql import PostgreSQLDatabase
from framework.registry import TenantToolState, tool_registry
from framework.services.agent_resource_tool_requirements import resolve_agent_tool_snapshot
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.customer_toolkit_service import _deactivate_tool, _reactivate_tool
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE
from framework.tools.catalog import BASELINE_TOOL_LABELS
from framework.tools.tool import Tool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.fixture(autouse=True)
async def _restore_bundled_tool_catalog_after_test(monkeypatch: pytest.MonkeyPatch):
    """Undo test-local catalog convergence before the next shared-DB test.

    Several cases intentionally converge a one-tool runtime snapshot, which
    correctly deactivates every other system tool as removed from code. The
    serial CI shard reuses one disposable tenant, so restore the real runtime
    snapshot after monkeypatch teardown instead of leaking that mutation into
    later KB/artifact/sub-agent contract tests.
    """

    async def restore_catalog() -> None:
        database = await _make_database()
        try:
            await TenantToolState().sync_system_tools_to_db(database)
        finally:
            await database.close()

    # Required infrastructure is a fixture prerequisite, including standalone runs.
    await restore_catalog()
    yield
    monkeypatch.undo()
    await restore_catalog()


async def test_canonical_reader_counts_only_active_direct_catalog_assignments() -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"assignment-reader-{suffix}"
    agent_name = f"AssignmentReader{suffix}"
    active_catalog_tool_id = uuid4()
    deactivated_catalog_tool_id = uuid4()
    active_catalog_tool_name = f"assignment_reader_active_{suffix}"
    deactivated_catalog_tool_name = f"assignment_reader_inactive_{suffix}"

    async with database.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=agent_id, name=agent_name, is_system_agent=False),
                ToolModel(
                    id=active_catalog_tool_id,
                    name=active_catalog_tool_name,
                    description="Active reader probe",
                    source="custom",
                    is_active=True,
                ),
                ToolModel(
                    id=deactivated_catalog_tool_id,
                    name=deactivated_catalog_tool_name,
                    description="Inactive reader probe",
                    source="custom",
                    is_active=True,
                ),
            ]
        )
        await session.commit()

    try:
        await database.replace_agent_tool_assignments(
            agent_id,
            [str(active_catalog_tool_id), str(deactivated_catalog_tool_id)],
        )
        async with database.async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET is_active = false WHERE name = :tool_name"),
                {"tool_name": deactivated_catalog_tool_name},
            )
            await session.commit()

        snapshots = await get_active_agent_tool_assignments(database, [agent_id])

        assert snapshots[agent_id].agent_name == agent_name
        assert set(snapshots[agent_id].tool_names) == {
            active_catalog_tool_name,
            "get_cached_result",
            "search_current_conversation",
            "search_past_conversations",
            "read_conversation",
            "read_file",
            "search_attachments",
            "get_mention_context",
        }
        assert snapshots[agent_id].tool_count == 8
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [active_catalog_tool_name, deactivated_catalog_tool_name]},
            )
            await session.commit()
        await database.close()


async def _make_database() -> PostgreSQLDatabase:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    return database


async def test_resource_author_can_read_saved_drafts_after_tool_convergence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reopened drafts must be readable rather than reconstructed from summaries."""
    from agents.tool_defaults import get_system_agent_tool_defaults

    author_defaults = get_system_agent_tool_defaults()["ResourceAuthorAgent"]
    database = await _make_database()
    agent_id = f"draft-reader-{uuid4().hex}"
    agent_name = f"DraftReader{uuid4().hex}"
    # Redirect the real bundled defaults to a test-owned agent. No seeded tenant
    # agent or user assignment is required or modified by this regression.
    monkeypatch.setattr("agents.tool_defaults.get_system_agent_tool_defaults", lambda: {agent_name: author_defaults})
    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=True))
        await session.commit()
    try:
        await TenantToolState().sync_system_tools_to_db(database)
        assignments = await get_active_agent_tool_assignments(database, [agent_id])
        assert "get_cached_result" in assignments[agent_id].tool_names
        assert await _assignment(database, agent_id, "get_cached_result") == (True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.commit()
        await database.close()


async def _tool_updated_at(database: PostgreSQLDatabase, tool_name: str):
    async with database.async_session_factory() as session:
        row = (
            await session.execute(
                text("SELECT updated_at FROM tools WHERE name = :name"),
                {"name": tool_name},
            )
        ).first()
    return row.updated_at if row is not None else None


async def test_noop_system_tool_convergence_leaves_updated_at_stable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A repeated no-op tool sync must not bump ``tools.updated_at``.

    ``updated_at`` records catalog modifications; an unconditional bump on every
    startup would report changes where none occurred. Only a real
    description/config/active change may advance it.
    """
    database = await _make_database()
    suffix = uuid4().hex
    tool_name = f"noop_convergence_probe_{suffix}"
    runtime_tool = Tool(name=tool_name, description="Convergence probe v1", func=lambda: {"ok": True})
    state = TenantToolState()

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    monkeypatch.setattr("agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS", {})

    with tool_registry._lock:
        original_tools = dict(tool_registry._tools_by_name)
        original_ids = dict(tool_registry._tools_by_id)
        tool_registry._tools_by_name = {
            name: tool for name, tool in original_tools.items() if name in BASELINE_TOOL_LABELS
        }
        tool_registry._tools_by_name[tool_name] = runtime_tool
        tool_registry._tools_by_id = {tool.id: tool for tool in tool_registry._tools_by_name.values()}

    try:
        await state.sync_system_tools_to_db(database)
        first_updated_at = await _tool_updated_at(database, tool_name)
        assert first_updated_at is not None

        # No-op convergence: identical description/config/active must not touch updated_at.
        await state.sync_system_tools_to_db(database)
        assert await _tool_updated_at(database, tool_name) == first_updated_at

        # A real change still advances updated_at (each sync runs its own transaction).
        runtime_tool.description = "Convergence probe v2"
        await state.sync_system_tools_to_db(database)
        assert await _tool_updated_at(database, tool_name) > first_updated_at
    finally:
        with tool_registry._lock:
            tool_registry._tools_by_name = original_tools
            tool_registry._tools_by_id = original_ids
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE name = :tool_name"), {"tool_name": tool_name})
            await session.commit()
        await database.close()


async def _assignment(database: PostgreSQLDatabase, agent_id: str, tool_name: str) -> tuple[bool, str] | None:
    async with database.async_session_factory() as session:
        row = (
            await session.execute(
                text("""
                    SELECT at.is_active, at.assignment_source
                    FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id
                    WHERE at.agent_id = :agent_id AND t.name = :tool_name
                """),
                {"agent_id": agent_id, "tool_name": tool_name},
            )
        ).first()
    return (bool(row.is_active), str(row.assignment_source)) if row is not None else None


async def _tool_id(database: PostgreSQLDatabase, tool_name: str) -> str:
    async with database.async_session_factory() as session:
        value = await session.scalar(
            text("SELECT id::text FROM tools WHERE name = :tool_name"),
            {"tool_name": tool_name},
        )
    assert value is not None
    return str(value)


async def _artifact_assignment(
    database: PostgreSQLDatabase,
    agent_id: str,
    artifact_id,
) -> tuple[bool, str] | None:
    async with database.async_session_factory() as session:
        row = (
            await session.execute(
                text("""
                    SELECT is_active, assignment_source
                    FROM agent_artifacts
                    WHERE agent_id = :agent_id
                      AND artifact_id = CAST(:artifact_id AS uuid)
                """),
                {"agent_id": agent_id, "artifact_id": str(artifact_id)},
            )
        ).first()
    return (bool(row.is_active), str(row.assignment_source)) if row is not None else None


async def test_user_choices_override_extension_default_through_later_convergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"assignment-authority-{suffix}"
    agent_name = f"AssignmentAuthority{suffix}"
    tool_name = f"assignment_authority_tool_{suffix}"
    runtime_tool = Tool(name=tool_name, description="Assignment authority probe", func=lambda: {"ok": True})
    state = TenantToolState()
    from framework.extensions.contributions import extension_contribution_registry

    contribution_snapshot = extension_contribution_registry.snapshot()

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        await session.commit()

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    monkeypatch.setattr(
        "agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS",
        {},
    )
    extension_contribution_registry.register_agent_tool_defaults(agent_name, {tool_name})

    with tool_registry._lock:
        original_tools = dict(tool_registry._tools_by_name)
        original_ids = dict(tool_registry._tools_by_id)
        tool_registry._tools_by_name = {
            name: tool for name, tool in original_tools.items() if name in BASELINE_TOOL_LABELS
        }
        tool_registry._tools_by_name[tool_name] = runtime_tool
        tool_registry._tools_by_id = {tool.id: tool for tool in tool_registry._tools_by_name.values()}

    try:
        await state.sync_system_tools_to_db(database)
        assert await _assignment(database, agent_id, tool_name) == (True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)
        tool_id = await _tool_id(database, tool_name)

        await state.sync_system_tools_to_db(database)
        assert await _tool_id(database, tool_name) == tool_id

        await database.unassign_tool_from_agent(agent_id, tool_id)
        assert await _assignment(database, agent_id, tool_name) == (False, USER_ASSIGNMENT_SOURCE)
        await state.sync_system_tools_to_db(database)
        assert await _assignment(database, agent_id, tool_name) == (False, USER_ASSIGNMENT_SOURCE)

        await database.assign_tool_to_agent(agent_id, tool_id)
        assert await _assignment(database, agent_id, tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        await state.sync_system_tools_to_db(database)
        assert await _assignment(database, agent_id, tool_name) == (True, USER_ASSIGNMENT_SOURCE)
    finally:
        extension_contribution_registry.restore(contribution_snapshot)
        with tool_registry._lock:
            tool_registry._tools_by_name = original_tools
            tool_registry._tools_by_id = original_ids
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE name = :tool_name"), {"tool_name": tool_name})
            await session.commit()
        await database.close()


async def test_removed_domain_default_prunes_only_system_owned_assignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_ids = {
        "system": f"removed-domain-default-system-{suffix}",
        "user_active": f"removed-domain-default-active-{suffix}",
        "user_inactive": f"removed-domain-default-inactive-{suffix}",
    }
    agent_names = {key: f"RemovedDomainDefault{key.title().replace('_', '')}{suffix}" for key in agent_ids}
    tool_name = f"removed_domain_default_tool_{suffix}"
    runtime_tool = Tool(name=tool_name, description="Removed domain default probe", func=lambda: {"ok": True})
    state = TenantToolState()

    async with database.async_session_factory() as session:
        session.add_all(
            [Agent(id=agent_id, name=agent_names[key], is_system_agent=True) for key, agent_id in agent_ids.items()]
        )
        await session.commit()

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    monkeypatch.setattr(
        "agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS",
        {agent_name: frozenset({tool_name}) for agent_name in agent_names.values()},
    )

    with tool_registry._lock:
        original_tools = dict(tool_registry._tools_by_name)
        original_ids = dict(tool_registry._tools_by_id)
        tool_registry._tools_by_name = {
            name: tool for name, tool in original_tools.items() if name in BASELINE_TOOL_LABELS
        }
        tool_registry._tools_by_name[tool_name] = runtime_tool
        tool_registry._tools_by_id = {tool.id: tool for tool in tool_registry._tools_by_name.values()}

    try:
        await state.sync_system_tools_to_db(database)
        tool_id = await _tool_id(database, tool_name)
        for agent_id in agent_ids.values():
            assert await _assignment(database, agent_id, tool_name) == (
                True,
                SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
            )

        await database.assign_tool_to_agent(agent_ids["user_active"], tool_id)
        await database.unassign_tool_from_agent(agent_ids["user_inactive"], tool_id)

        monkeypatch.setattr(
            "agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS",
            {agent_name: frozenset() for agent_name in agent_names.values()},
        )
        await state.sync_system_tools_to_db(database)

        assert await _assignment(database, agent_ids["system"], tool_name) is None
        assert await _assignment(database, agent_ids["user_active"], tool_name) == (
            True,
            USER_ASSIGNMENT_SOURCE,
        )
        assert await _assignment(database, agent_ids["user_inactive"], tool_name) == (
            False,
            USER_ASSIGNMENT_SOURCE,
        )
    finally:
        with tool_registry._lock:
            tool_registry._tools_by_name = original_tools
            tool_registry._tools_by_id = original_ids
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(CAST(:agent_ids AS text[]))"),
                {"agent_ids": list(agent_ids.values())},
            )
            await session.execute(text("DELETE FROM tools WHERE name = :tool_name"), {"tool_name": tool_name})
            await session.commit()
        await database.close()


async def test_user_snapshot_preserves_existing_choices_and_receives_future_defaults(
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
    assigned_tool_name = f"assignment_selected_{suffix}"
    omitted_tool_name = f"assignment_omitted_{suffix}"
    assigned_tool_id = uuid4()
    omitted_tool_id = uuid4()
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
                    id=assigned_tool_id,
                    name=assigned_tool_name,
                    description="Selected snapshot probe",
                    source="custom",
                    is_active=True,
                ),
                ToolModel(
                    id=omitted_tool_id,
                    name=omitted_tool_name,
                    description="Omitted snapshot probe",
                    source="custom",
                    is_active=True,
                ),
            ]
        )
        await session.commit()

    await database.replace_agent_tool_assignments(empty_agent_id, [])
    await database.replace_agent_tool_assignments(partial_agent_id, [str(assigned_tool_id)])
    await database.replace_agent_tool_assignments(full_agent_id, [str(assigned_tool_id), str(omitted_tool_id)])

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    monkeypatch.setattr(
        "agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS",
        {
            empty_agent_name: frozenset({future_tool_name}),
            partial_agent_name: frozenset({future_tool_name}),
            full_agent_name: frozenset({future_tool_name}),
            control_agent_name: frozenset({future_tool_name}),
        },
    )

    with tool_registry._lock:
        original_tools = dict(tool_registry._tools_by_name)
        original_ids = dict(tool_registry._tools_by_id)
        tool_registry._tools_by_name = {future_tool_name: future_tool}
        tool_registry._tools_by_id = {future_tool.id: future_tool}

    try:
        await state.sync_system_tools_to_db(database)

        for agent_id in (empty_agent_id, partial_agent_id, full_agent_id, control_agent_id):
            assert await _assignment(database, agent_id, future_tool_name) == (
                True,
                SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
            )
    finally:
        with tool_registry._lock:
            tool_registry._tools_by_name = original_tools
            tool_registry._tools_by_id = original_ids
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(CAST(:agent_ids AS text[]))"),
                {"agent_ids": [empty_agent_id, partial_agent_id, full_agent_id, control_agent_id]},
            )
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [assigned_tool_name, omitted_tool_name, future_tool_name]},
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
                source="toolkit",
                is_active=True,
            )
        )
        await session.flush()
        await session.execute(
            text("""
                INSERT INTO agent_tools (
                    agent_id, tool_id, config, is_active, assignment_source
                )
                VALUES (
                    :agent_id, CAST(:tool_id AS uuid), '{}'::jsonb, true, :assignment_source
                )
            """),
            {
                "agent_id": agent_id,
                "tool_id": str(customer_tool_id),
                "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
            },
        )
        await session.commit()

    async with database.async_session_factory() as session:
        await _deactivate_tool(session, str(customer_tool_id))
        await session.commit()
    assert await _assignment(database, agent_id, customer_tool_name) == (
        False,
        SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    )

    async with database.async_session_factory() as session:
        await _reactivate_tool(session, str(customer_tool_id))
        await session.commit()
    assert await _assignment(database, agent_id, customer_tool_name) == (
        False,
        SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    )

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    monkeypatch.setattr(
        "agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS",
        {agent_name: frozenset({future_tool_name})},
    )

    with tool_registry._lock:
        original_tools = dict(tool_registry._tools_by_name)
        original_ids = dict(tool_registry._tools_by_id)
        tool_registry._tools_by_name = {future_tool_name: future_tool}
        tool_registry._tools_by_id = {future_tool.id: future_tool}

    try:
        await state.sync_system_tools_to_db(database)
        assert await _assignment(database, agent_id, future_tool_name) == (
            True,
            SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
        )
    finally:
        with tool_registry._lock:
            tool_registry._tools_by_name = original_tools
            tool_registry._tools_by_id = original_ids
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
    assigned_tool_name = f"assignment_active_{suffix}"
    unselected_tool_name = f"assignment_other_{suffix}"
    inactive_catalog_tool_name = f"assignment_inactive_{suffix}"
    assigned_tool_id = uuid4()
    unselected_tool_id = uuid4()
    inactive_catalog_tool_id = uuid4()
    missing_tool_id = uuid4()

    try:
        async with database.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=f"AssignmentReplace{suffix}", is_system_agent=False))
            session.add_all(
                [
                    ToolModel(
                        id=assigned_tool_id,
                        name=assigned_tool_name,
                        description="active assignment probe",
                        source="custom",
                        is_active=True,
                    ),
                    ToolModel(
                        id=unselected_tool_id,
                        name=unselected_tool_name,
                        description="other assignment probe",
                        source="custom",
                        is_active=True,
                    ),
                    ToolModel(
                        id=inactive_catalog_tool_id,
                        name=inactive_catalog_tool_name,
                        description="inactive assignment probe",
                        source="custom",
                        is_active=False,
                    ),
                ]
            )
            await session.commit()

        await database.replace_agent_tool_assignments(agent_id, [])
        assert await _assignment(database, agent_id, assigned_tool_name) == (False, USER_ASSIGNMENT_SOURCE)
        assert await _assignment(database, agent_id, unselected_tool_name) == (False, USER_ASSIGNMENT_SOURCE)

        await database.replace_agent_tool_assignments(agent_id, [str(assigned_tool_id)])
        assert await _assignment(database, agent_id, assigned_tool_name) == (True, USER_ASSIGNMENT_SOURCE)

        with pytest.raises(ValueError, match="Duplicate tool id"):
            await database.replace_agent_tool_assignments(agent_id, [str(assigned_tool_id), str(assigned_tool_id)])
        assert await _assignment(database, agent_id, assigned_tool_name) == (True, USER_ASSIGNMENT_SOURCE)

        for invalid_id, invalid_name in (
            (missing_tool_id, f"assignment_missing_{suffix}"),
            (inactive_catalog_tool_id, inactive_catalog_tool_name),
        ):
            with pytest.raises(ValueError, match="not found or inactive"):
                await database.replace_agent_tool_assignments(agent_id, [str(assigned_tool_id), str(invalid_id)])
            assert await _assignment(database, agent_id, assigned_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
            assert await _assignment(database, agent_id, invalid_name) is None

            with pytest.raises(ValueError, match="active tool or agent not found"):
                await database.assign_tool_to_agent(agent_id, str(invalid_id))
            assert await _assignment(database, agent_id, invalid_name) is None

        async with database.async_session_factory() as session:
            with pytest.raises(IntegrityError):
                await session.execute(
                    text("""
                        INSERT INTO agent_tools (
                            agent_id, tool_id, config, is_active, assignment_source
                        )
                        VALUES (:agent_id, CAST(:tool_id AS uuid), '{}'::jsonb, true, 'user')
                    """),
                    {"agent_id": agent_id, "tool_id": str(missing_tool_id)},
                )
                await session.commit()
            await session.rollback()
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [assigned_tool_name, unselected_tool_name, inactive_catalog_tool_name]},
            )
            await session.commit()
        await database.close()


async def test_full_agent_configuration_failure_rolls_back_every_assignment() -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"configuration-update-atomic-{suffix}"
    tool_id = uuid4()
    tool_name = f"configuration_update_tool_{suffix}"
    missing_artifact_id = uuid4()

    try:
        async with database.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=f"ConfigurationUpdateAtomic{suffix}", description="Original"))
            session.add(
                ToolModel(
                    id=tool_id,
                    name=tool_name,
                    description="configuration transaction probe",
                    source="custom",
                    is_active=True,
                )
            )
            await session.commit()

        await database.replace_agent_tool_assignments(agent_id, [str(tool_id)])

        with pytest.raises(IntegrityError):
            await database.update_agent_configuration(
                agent_id,
                {"description": "Must roll back"},
                tool_ids=[],
                artifact_ids=[str(missing_artifact_id)],
            )

        persisted_agent = await database.get_agent(agent_id)
        assert persisted_agent is not None
        assert persisted_agent.description == "Original"
        assert await _assignment(database, agent_id, tool_name) == (True, USER_ASSIGNMENT_SOURCE)
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE id = :tool_id"), {"tool_id": tool_id})
            await session.commit()
        await database.close()


async def test_artifact_attach_snapshot_preserves_existing_assignment_provenance() -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"artifact-preserve-source-{suffix}"
    existing_artifact_id = uuid4()
    new_artifact_id = uuid4()

    try:
        async with database.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=f"ArtifactPreserveSource{suffix}"))
            session.add_all(
                [
                    ArtifactModel(
                        id=existing_artifact_id,
                        name=f"artifact_preserve_existing_{suffix}",
                        description="Existing system artifact",
                        label="Existing artifact",
                        available=True,
                        is_active=True,
                    ),
                    ArtifactModel(
                        id=new_artifact_id,
                        name=f"artifact_preserve_new_{suffix}",
                        description="New user artifact",
                        label="New artifact",
                        available=True,
                        is_active=True,
                    ),
                ]
            )
            await session.flush()
            await session.execute(
                text("""
                    INSERT INTO agent_artifacts (
                        agent_id, artifact_id, is_active, assignment_source
                    )
                    VALUES (
                        :agent_id, CAST(:artifact_id AS uuid), true, :assignment_source
                    ), (
                        :agent_id, CAST(:reactivated_artifact_id AS uuid), false, :assignment_source
                    )
                """),
                {
                    "agent_id": agent_id,
                    "artifact_id": str(existing_artifact_id),
                    "reactivated_artifact_id": str(new_artifact_id),
                    "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
                },
            )
            await session.commit()

        async with database.async_session_factory() as session:
            await database.replace_agent_assignments_in_session(
                session,
                agent_id,
                artifact_ids=[str(new_artifact_id)],
                add_artifact_ids=True,
            )
            await session.commit()

        assert await _artifact_assignment(database, agent_id, existing_artifact_id) == (
            True,
            SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
        )
        assert await _artifact_assignment(database, agent_id, new_artifact_id) == (
            True,
            USER_ASSIGNMENT_SOURCE,
        )
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM artifacts WHERE id = ANY(CAST(:artifact_ids AS uuid[]))"),
                {"artifact_ids": [str(existing_artifact_id), str(new_artifact_id)]},
            )
            await session.commit()
        await database.close()


async def _seed_active_tool(database: PostgreSQLDatabase, tool_id, tool_name: str) -> None:
    async with database.async_session_factory() as session:
        session.add(
            ToolModel(
                id=tool_id,
                name=tool_name,
                description="preserve-provenance probe",
                source="custom",
                is_active=True,
            )
        )
        await session.commit()


async def _seed_assignment(
    database: PostgreSQLDatabase,
    agent_id: str,
    tool_id,
    assignment_source: str,
    *,
    is_active: bool = True,
) -> None:
    async with database.async_session_factory() as session:
        await session.execute(
            text("""
                INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                VALUES (:agent_id, CAST(:tool_id AS uuid), '{}'::jsonb, :is_active, :assignment_source)
            """),
            {
                "agent_id": agent_id,
                "tool_id": str(tool_id),
                "is_active": is_active,
                "assignment_source": assignment_source,
            },
        )
        await session.commit()


async def test_resource_only_update_preserves_provenance_and_creates_no_off_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resource-only (preserve) snapshot keeps provenance, grants required tools,
    creates no off-rows, and leaves later system convergence able to grant defaults."""
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"preserve-provenance-{suffix}"
    agent_name = f"PreserveProvenance{suffix}"
    user_tool_id = uuid4()
    system_tool_id = uuid4()
    unrelated_tool_id = uuid4()
    required_tool_id = uuid4()
    user_tool_name = f"preserve_user_{suffix}"
    system_tool_name = f"preserve_system_{suffix}"
    unrelated_tool_name = f"preserve_unrelated_{suffix}"
    required_tool_name = f"preserve_required_{suffix}"
    future_tool_name = f"preserve_future_{suffix}"
    future_tool = Tool(name=future_tool_name, description="Future default probe", func=lambda: {"ok": True})
    state = TenantToolState()

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        await session.commit()
    await _seed_active_tool(database, user_tool_id, user_tool_name)
    await _seed_active_tool(database, system_tool_id, system_tool_name)
    await _seed_active_tool(database, unrelated_tool_id, unrelated_tool_name)
    await _seed_active_tool(database, required_tool_id, required_tool_name)
    await _seed_assignment(database, agent_id, user_tool_id, USER_ASSIGNMENT_SOURCE)
    await _seed_assignment(database, agent_id, system_tool_id, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)

    try:
        # Resource-only update: the desired set is the current active tools plus a
        # newly-required tool (as the service computes after expanding a resource).
        await database.update_agent_configuration(
            agent_id,
            {},
            tool_ids=[str(user_tool_id), str(system_tool_id), str(required_tool_id)],
            preserve_existing_tool_sources=True,
        )

        assert await _assignment(database, agent_id, system_tool_name) == (True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)
        assert await _assignment(database, agent_id, user_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        # Newly-required rows are stamped user-owned so default reassignment pruning cannot flap them.
        assert await _assignment(database, agent_id, required_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        # No off-row is written for an unrelated catalog tool.
        assert await _assignment(database, agent_id, unrelated_tool_name) is None

        # System convergence can still grant a brand-new manifest default afterwards.
        monkeypatch.setattr(
            "framework.tools.discovery.import_tool_modules",
            lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
        )
        monkeypatch.setattr(
            "agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS",
            {agent_name: frozenset({future_tool_name})},
        )
        with tool_registry._lock:
            original_tools = dict(tool_registry._tools_by_name)
            original_ids = dict(tool_registry._tools_by_id)
            tool_registry._tools_by_name = {future_tool_name: future_tool}
            tool_registry._tools_by_id = {future_tool.id: future_tool}
        try:
            await state.sync_system_tools_to_db(database)
            assert await _assignment(database, agent_id, future_tool_name) == (True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)
        finally:
            with tool_registry._lock:
                tool_registry._tools_by_name = original_tools
                tool_registry._tools_by_id = original_ids
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {
                    "tool_names": [
                        user_tool_name,
                        system_tool_name,
                        unrelated_tool_name,
                        required_tool_name,
                        future_tool_name,
                    ]
                },
            )
            await session.commit()
        await database.close()


async def test_explicit_tool_update_flips_snapshot_to_user_owned() -> None:
    """An explicit tool_ids update writes an exact user-owned snapshot: it deactivates
    the omitted rows (including a prior system_default) and flips their provenance."""
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"explicit-user-owned-{suffix}"
    agent_name = f"ExplicitUserOwned{suffix}"
    user_tool_id = uuid4()
    system_tool_id = uuid4()
    user_tool_name = f"explicit_user_{suffix}"
    system_tool_name = f"explicit_system_{suffix}"

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        await session.commit()
    await _seed_active_tool(database, user_tool_id, user_tool_name)
    await _seed_active_tool(database, system_tool_id, system_tool_name)
    await _seed_assignment(database, agent_id, user_tool_id, USER_ASSIGNMENT_SOURCE)
    await _seed_assignment(database, agent_id, system_tool_id, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)

    try:
        await database.update_agent_configuration(
            agent_id,
            {},
            tool_ids=[str(user_tool_id)],
            preserve_existing_tool_sources=False,
        )

        assert await _assignment(database, agent_id, user_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        assert await _assignment(database, agent_id, system_tool_name) == (False, USER_ASSIGNMENT_SOURCE)
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [user_tool_name, system_tool_name]},
            )
            await session.commit()
        await database.close()


async def test_assigned_but_catalog_disabled_tool_round_trips_through_save() -> None:
    """An assigned tool disabled at the catalog survives a hydrate -> save exact
    snapshot, while a never-assigned inactive tool still fails loudly."""
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"disabled-round-trip-{suffix}"
    agent_name = f"DisabledRoundTrip{suffix}"
    active_tool_id = uuid4()
    disabled_tool_id = uuid4()
    never_assigned_inactive_id = uuid4()
    active_tool_name = f"round_trip_active_{suffix}"
    disabled_tool_name = f"round_trip_disabled_{suffix}"
    never_assigned_inactive_name = f"round_trip_unknown_{suffix}"

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        session.add(
            ToolModel(
                id=never_assigned_inactive_id,
                name=never_assigned_inactive_name,
                description="never assigned inactive probe",
                source="custom",
                is_active=False,
            )
        )
        await session.commit()
    await _seed_active_tool(database, active_tool_id, active_tool_name)
    await _seed_active_tool(database, disabled_tool_id, disabled_tool_name)

    try:
        await database.replace_agent_tool_assignments(agent_id, [str(active_tool_id), str(disabled_tool_id)])
        assert await _assignment(database, agent_id, disabled_tool_name) == (True, USER_ASSIGNMENT_SOURCE)

        # Disable the assigned tool at the catalog level.
        async with database.async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET is_active = false WHERE id = :tool_id"),
                {"tool_id": str(disabled_tool_id)},
            )
            await session.commit()

        # The client hydrates the exact selection (including the disabled-but-assigned
        # tool) and saves it again: the save must not 422, and the tool stays active.
        await database.replace_agent_tool_assignments(agent_id, [str(active_tool_id), str(disabled_tool_id)])
        assert await _assignment(database, agent_id, active_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        assert await _assignment(database, agent_id, disabled_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        async with database.async_session_factory() as session:
            catalog_active = await session.scalar(
                text("SELECT is_active FROM tools WHERE id = :tool_id"),
                {"tool_id": str(disabled_tool_id)},
            )
        assert catalog_active is False

        # A never-assigned inactive id still fails loudly.
        with pytest.raises(ValueError, match="not found or inactive"):
            await database.replace_agent_tool_assignments(
                agent_id, [str(active_tool_id), str(never_assigned_inactive_id)]
            )
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [active_tool_name, disabled_tool_name, never_assigned_inactive_name]},
            )
            await session.commit()
        await database.close()


async def test_resolve_agent_tool_snapshot_merges_current_and_reports_preserve() -> None:
    """The shared resolver reads the current snapshot under the agent lock and reports
    preserve=True only when tools were not explicitly requested."""
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"resolve-snapshot-{suffix}"
    agent_name = f"ResolveSnapshot{suffix}"
    tool_id = uuid4()
    tool_name = f"resolve_current_{suffix}"

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        await session.commit()
    await _seed_active_tool(database, tool_id, tool_name)
    await _seed_assignment(database, agent_id, tool_id, USER_ASSIGNMENT_SOURCE)

    try:
        async with database.async_session_factory() as session:
            expanded, preserve = await resolve_agent_tool_snapshot(
                session,
                agent_id,
                requested_tool_ids=None,
                requested_kb_ids=None,
                requested_skill_ids=None,
                requested_artifact_ids=[],
            )
        assert preserve is True
        assert expanded == [str(tool_id)]

        async with database.async_session_factory() as session:
            expanded_explicit, preserve_explicit = await resolve_agent_tool_snapshot(
                session,
                agent_id,
                requested_tool_ids=[],
                requested_kb_ids=None,
                requested_skill_ids=None,
                requested_artifact_ids=None,
            )
        assert preserve_explicit is False
        assert expanded_explicit == []
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE name = :tool_name"), {"tool_name": tool_name})
            await session.commit()
        await database.close()
