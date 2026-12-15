"""Database-backed contract tests for authoritative agent-tool assignments."""

from __future__ import annotations

from dataclasses import replace
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from framework.agent_tool_requirements import sync_agent_tool_requirements
from framework.bootstrap.tenant_tools import create_tenant_tool_state
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.catalog.agent_tool_assignment_service import (
    get_active_agent_tool_assignments,
    get_active_agent_tool_counts,
)
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, ToolModel
from framework.database.postgresql import PostgreSQLSessionPool
from framework.extensions.contributions import extension_contribution_registry
from framework.tool_catalog import BASELINE_TOOL_LABELS
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE
from framework.tools.customer_toolkit_service import _archive_tool, _restore_tool
from framework.tools.registry import tool_registry
from framework.tools.tool import Tool
from tests.fixtures.agent_assignments import replace_agent_tools, update_agent_configuration

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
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
            await create_tenant_tool_state().sync_system_tools_to_db(database)
        finally:
            await database.close()

    contribution_snapshot = extension_contribution_registry.snapshot()
    # Required infrastructure is a fixture prerequisite, including standalone runs.
    await restore_catalog()
    yield
    monkeypatch.undo()
    extension_contribution_registry.restore(contribution_snapshot)
    await restore_catalog()


def _set_composed_tool_defaults(defaults: dict[str, frozenset[str]]) -> None:
    snapshot = extension_contribution_registry.snapshot()
    extension_contribution_registry.restore(replace(snapshot, agent_tool_defaults=dict(defaults)))


@pytest.mark.protected_behavior("security-0015")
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
                    is_public=True,
                    id=active_catalog_tool_id,
                    name=active_catalog_tool_name,
                    description="Active reader probe",
                    source="custom",
                ),
                ToolModel(
                    is_public=True,
                    id=deactivated_catalog_tool_id,
                    name=deactivated_catalog_tool_name,
                    description="Inactive reader probe",
                    source="custom",
                ),
            ]
        )
        await session.commit()

    try:
        await replace_agent_tools(
            database,
            agent_id,
            [str(active_catalog_tool_id), str(deactivated_catalog_tool_id)],
        )
        async with database.async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET available = false WHERE name = :tool_name"),
                {"tool_name": deactivated_catalog_tool_name},
            )
            await session.commit()

        snapshots = await get_active_agent_tool_assignments(database, [agent_id])

        assert snapshots[agent_id].agent_name == agent_name
        assert set(snapshots[agent_id].tool_names) == {
            active_catalog_tool_name,
            "get_current_time",
            "get_cached_result",
            "search_current_conversation",
            "search_past_conversations",
            "read_conversation",
            "read_attachment",
            "search_attachments",
            "search_attachment_text",
            "get_mention_context",
        }
        assert snapshots[agent_id].tool_count == 10
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [active_catalog_tool_name, deactivated_catalog_tool_name]},
            )
            await session.commit()
        await database.close()


async def _make_database() -> PostgreSQLSessionPool:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    return database


@pytest.mark.protected_behavior("security-0019")
async def test_main_agent_can_read_saved_drafts_after_tool_convergence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reopened drafts must be readable rather than reconstructed from summaries."""
    author_defaults = extension_contribution_registry.agent_tool_defaults()["MainAgent"]
    database = await _make_database()
    agent_id = f"draft-reader-{uuid4().hex}"
    agent_name = f"DraftReader{uuid4().hex}"
    # Redirect the real bundled defaults to a test-owned agent. No seeded tenant
    # agent or user assignment is required or modified by this regression.
    _set_composed_tool_defaults({agent_name: author_defaults})
    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=True))
        await session.commit()
    try:
        # Tenant convergence is the tool sync followed by requirement sync; get_cached_result is a baseline
        # requirement of every agent, not a persisted bundled default.
        await create_tenant_tool_state().sync_system_tools_to_db(database)
        await sync_agent_tool_requirements(database, agent_ids=[agent_id])
        assignments = await get_active_agent_tool_assignments(database, [agent_id])
        assert {"get_cached_result", "read_artifact"} <= set(assignments[agent_id].tool_names)
        for name in ("get_cached_result", "read_artifact"):
            assert await _assignment(database, agent_id, name) == (True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.commit()
        await database.close()


async def _tool_updated_at(database: PostgreSQLSessionPool, tool_name: str):
    async with database.async_session_factory() as session:
        row = (
            await session.execute(
                text("SELECT updated_at FROM tools WHERE name = :name"),
                {"name": tool_name},
            )
        ).first()
    return row.updated_at if row is not None else None


@pytest.mark.protected_behavior("security-0020")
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
    state = create_tenant_tool_state()

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    _set_composed_tool_defaults({})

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


async def _assignment(database: PostgreSQLSessionPool, agent_id: str, tool_name: str) -> tuple[bool, str] | None:
    async with database.async_session_factory() as session:
        row = (
            await session.execute(
                text("""
                    SELECT (at.archived_at IS NULL) AS is_active, at.assignment_source
                    FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id
                    WHERE at.agent_id = :agent_id AND t.name = :tool_name
                """),
                {"agent_id": agent_id, "tool_name": tool_name},
            )
        ).first()
    return (bool(row.is_active), str(row.assignment_source)) if row is not None else None


async def _tool_id(database: PostgreSQLSessionPool, tool_name: str) -> str:
    async with database.async_session_factory() as session:
        value = await session.scalar(
            text("SELECT id::text FROM tools WHERE name = :tool_name"),
            {"tool_name": tool_name},
        )
    assert value is not None
    return str(value)


async def _artifact_assignment(
    database: PostgreSQLSessionPool,
    agent_id: str,
    artifact_id,
) -> tuple[bool, str] | None:
    async with database.async_session_factory() as session:
        row = (
            await session.execute(
                text("""
                    SELECT (archived_at IS NULL) AS is_active, assignment_source
                    FROM agent_artifacts
                    WHERE agent_id = :agent_id
                      AND artifact_id = CAST(:artifact_id AS uuid)
                """),
                {"agent_id": agent_id, "artifact_id": str(artifact_id)},
            )
        ).first()
    return (bool(row.is_active), str(row.assignment_source)) if row is not None else None


@pytest.mark.protected_behavior("security-0023")
async def test_user_choices_override_extension_default_through_later_convergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"assignment-authority-{suffix}"
    agent_name = f"AssignmentAuthority{suffix}"
    tool_name = f"assignment_authority_tool_{suffix}"
    runtime_tool = Tool(name=tool_name, description="Assignment authority probe", func=lambda: {"ok": True})
    state = create_tenant_tool_state()
    from framework.extensions.contributions import extension_contribution_registry

    contribution_snapshot = extension_contribution_registry.snapshot()

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        await session.commit()

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    _set_composed_tool_defaults({})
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

        await AgentCatalogStore(database).unassign_tool_from_agent(agent_id, tool_id)
        assert await _assignment(database, agent_id, tool_name) == (False, USER_ASSIGNMENT_SOURCE)
        await state.sync_system_tools_to_db(database)
        assert await _assignment(database, agent_id, tool_name) == (False, USER_ASSIGNMENT_SOURCE)

        await AgentCatalogStore(database).assign_tool_to_agent(agent_id, tool_id)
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


@pytest.mark.protected_behavior("security-0021")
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
    state = create_tenant_tool_state()

    async with database.async_session_factory() as session:
        session.add_all(
            [Agent(id=agent_id, name=agent_names[key], is_system_agent=True) for key, agent_id in agent_ids.items()]
        )
        await session.commit()

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    _set_composed_tool_defaults({agent_name: frozenset({tool_name}) for agent_name in agent_names.values()})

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

        await AgentCatalogStore(database).assign_tool_to_agent(agent_ids["user_active"], tool_id)
        await AgentCatalogStore(database).unassign_tool_from_agent(agent_ids["user_inactive"], tool_id)

        _set_composed_tool_defaults({agent_name: frozenset() for agent_name in agent_names.values()})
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


@pytest.mark.protected_behavior("security-0024")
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
    state = create_tenant_tool_state()

    async with database.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=empty_agent_id, name=empty_agent_name, is_system_agent=False),
                Agent(id=partial_agent_id, name=partial_agent_name, is_system_agent=False),
                Agent(id=full_agent_id, name=full_agent_name, is_system_agent=False),
                Agent(id=control_agent_id, name=control_agent_name, is_system_agent=False),
                ToolModel(
                    is_public=True,
                    id=assigned_tool_id,
                    name=assigned_tool_name,
                    description="Selected snapshot probe",
                    source="custom",
                ),
                ToolModel(
                    is_public=True,
                    id=omitted_tool_id,
                    name=omitted_tool_name,
                    description="Omitted snapshot probe",
                    source="custom",
                ),
            ]
        )
        await session.commit()

    await replace_agent_tools(database, empty_agent_id, [])
    await replace_agent_tools(database, partial_agent_id, [str(assigned_tool_id)])
    await replace_agent_tools(database, full_agent_id, [str(assigned_tool_id), str(omitted_tool_id)])

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    _set_composed_tool_defaults(
        {
            empty_agent_name: frozenset({future_tool_name}),
            partial_agent_name: frozenset({future_tool_name}),
            full_agent_name: frozenset({future_tool_name}),
            control_agent_name: frozenset({future_tool_name}),
        }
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


@pytest.mark.protected_behavior("security-0018")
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
    state = create_tenant_tool_state()

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        session.add(
            ToolModel(
                is_public=True,
                id=customer_tool_id,
                name=customer_tool_name,
                description="Customer tool provenance probe",
                source="toolkit",
            )
        )
        await session.flush()
        await session.execute(
            text("""
                INSERT INTO agent_tools (
                    agent_id, tool_id, config, archived_at, assignment_source
                )
                VALUES (
                    :agent_id, CAST(:tool_id AS uuid), '{}'::jsonb, NULL, :assignment_source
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
        await _archive_tool(session, str(customer_tool_id))
        await session.commit()
    assert await _assignment(database, agent_id, customer_tool_name) == (
        False,
        SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    )

    async with database.async_session_factory() as session:
        await _restore_tool(session, str(customer_tool_id))
        await session.commit()
    assert await _assignment(database, agent_id, customer_tool_name) == (
        False,
        SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    )

    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    _set_composed_tool_defaults({agent_name: frozenset({future_tool_name})})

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


@pytest.mark.protected_behavior("security-0016")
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
                        is_public=True,
                        id=assigned_tool_id,
                        name=assigned_tool_name,
                        description="active assignment probe",
                        source="custom",
                    ),
                    ToolModel(
                        is_public=True,
                        id=unselected_tool_id,
                        name=unselected_tool_name,
                        description="other assignment probe",
                        source="custom",
                    ),
                    ToolModel(
                        is_public=True,
                        id=inactive_catalog_tool_id,
                        name=inactive_catalog_tool_name,
                        description="inactive assignment probe",
                        source="custom",
                        available=False,
                    ),
                ]
            )
            await session.commit()

        await replace_agent_tools(database, agent_id, [])
        assert await _assignment(database, agent_id, assigned_tool_name) == (False, USER_ASSIGNMENT_SOURCE)
        assert await _assignment(database, agent_id, unselected_tool_name) == (False, USER_ASSIGNMENT_SOURCE)

        await replace_agent_tools(database, agent_id, [str(assigned_tool_id)])
        assert await _assignment(database, agent_id, assigned_tool_name) == (True, USER_ASSIGNMENT_SOURCE)

        with pytest.raises(ValueError, match="Duplicate tool id"):
            await replace_agent_tools(database, agent_id, [str(assigned_tool_id), str(assigned_tool_id)])
        assert await _assignment(database, agent_id, assigned_tool_name) == (True, USER_ASSIGNMENT_SOURCE)

        for invalid_id, invalid_name in (
            (missing_tool_id, f"assignment_missing_{suffix}"),
            (inactive_catalog_tool_id, inactive_catalog_tool_name),
        ):
            with pytest.raises(ValueError, match="not found or inactive"):
                await replace_agent_tools(database, agent_id, [str(assigned_tool_id), str(invalid_id)])
            assert await _assignment(database, agent_id, assigned_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
            assert await _assignment(database, agent_id, invalid_name) is None

            with pytest.raises(ValueError, match="available tool or agent not found"):
                await AgentCatalogStore(database).assign_tool_to_agent(agent_id, str(invalid_id))
            assert await _assignment(database, agent_id, invalid_name) is None

        async with database.async_session_factory() as session:
            with pytest.raises(IntegrityError):
                await session.execute(
                    text("""
                        INSERT INTO agent_tools (
                            agent_id, tool_id, config, archived_at, assignment_source
                        )
                        VALUES (:agent_id, CAST(:tool_id AS uuid), '{}'::jsonb, NULL, 'user')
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


@pytest.mark.protected_behavior("security-0013")
async def test_agent_configuration_rolls_back_scalar_and_tools_when_approval_override_is_missing() -> None:
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"configuration-update-atomic-{suffix}"
    tool_id = uuid4()
    tool_name = f"configuration_update_tool_{suffix}"
    missing_tool_id = uuid4()

    try:
        async with database.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=f"ConfigurationUpdateAtomic{suffix}", description="Original"))
            session.add(
                ToolModel(
                    is_public=True,
                    id=tool_id,
                    name=tool_name,
                    description="configuration transaction probe",
                    source="custom",
                )
            )
            await session.commit()

        await replace_agent_tools(database, agent_id, [str(tool_id)])

        with pytest.raises(ValueError, match="Active tool assignment"):
            await update_agent_configuration(
                database,
                agent_id,
                {"description": "Must roll back"},
                tool_ids=[],
                tool_approval_overrides={str(missing_tool_id): True},
            )

        persisted_agent = await AgentDefinitionStore(database).get_agent(agent_id)
        assert persisted_agent is not None
        assert persisted_agent.description == "Original"
        assert await _assignment(database, agent_id, tool_name) == (True, USER_ASSIGNMENT_SOURCE)
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE id = :tool_id"), {"tool_id": tool_id})
            await session.commit()
        await database.close()


async def _seed_active_tool(database: PostgreSQLSessionPool, tool_id, tool_name: str) -> None:
    async with database.async_session_factory() as session:
        session.add(
            ToolModel(
                is_public=True,
                id=tool_id,
                name=tool_name,
                description="preserve-provenance probe",
                source="custom",
            )
        )
        await session.commit()


async def _seed_assignment(
    database: PostgreSQLSessionPool,
    agent_id: str,
    tool_id,
    assignment_source: str,
    *,
    is_active: bool = True,
) -> None:
    async with database.async_session_factory() as session:
        await session.execute(
            text("""
                INSERT INTO agent_tools (agent_id, tool_id, config, archived_at, assignment_source)
                VALUES (:agent_id, CAST(:tool_id AS uuid), '{}'::jsonb,
                    CASE WHEN :is_active THEN NULL ELSE now() END, :assignment_source)
            """),
            {
                "agent_id": agent_id,
                "tool_id": str(tool_id),
                "is_active": is_active,
                "assignment_source": assignment_source,
            },
        )
        await session.commit()


@pytest.mark.protected_behavior("security-0022")
async def test_resource_only_update_preserves_provenance_and_creates_no_off_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting tool_ids preserves explicit/system ownership without disabling catalog tools."""
    database = await _make_database()
    suffix = uuid4().hex
    agent_id = f"preserve-provenance-{suffix}"
    agent_name = f"PreserveProvenance{suffix}"
    user_tool_id = uuid4()
    system_tool_id = uuid4()
    unrelated_tool_id = uuid4()
    user_tool_name = f"preserve_user_{suffix}"
    system_tool_name = f"preserve_system_{suffix}"
    unrelated_tool_name = f"preserve_unrelated_{suffix}"
    future_tool_name = f"preserve_future_{suffix}"
    future_tool = Tool(name=future_tool_name, description="Future default probe", func=lambda: {"ok": True})
    state = create_tenant_tool_state()

    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_name, is_system_agent=False))
        await session.commit()
    await _seed_active_tool(database, user_tool_id, user_tool_name)
    await _seed_active_tool(database, system_tool_id, system_tool_name)
    await _seed_active_tool(database, unrelated_tool_id, unrelated_tool_name)
    await _seed_assignment(database, agent_id, user_tool_id, USER_ASSIGNMENT_SOURCE)
    await _seed_assignment(database, agent_id, system_tool_id, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)

    try:
        await update_agent_configuration(
            database,
            agent_id,
            {},
        )

        assert await _assignment(database, agent_id, system_tool_name) == (True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)
        assert await _assignment(database, agent_id, user_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        # No off-row is written for an unrelated catalog tool.
        assert await _assignment(database, agent_id, unrelated_tool_name) is None

        # System convergence can still grant a brand-new manifest default afterwards.
        monkeypatch.setattr(
            "framework.tools.discovery.import_tool_modules",
            lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
        )
        _set_composed_tool_defaults({agent_name: frozenset({future_tool_name})})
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
                        future_tool_name,
                    ]
                },
            )
            await session.commit()
        await database.close()


@pytest.mark.protected_behavior("security-0017")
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
        await update_agent_configuration(
            database,
            agent_id,
            {},
            tool_ids=[str(user_tool_id)],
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


@pytest.mark.protected_behavior("security-0014")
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
                is_public=True,
                id=never_assigned_inactive_id,
                name=never_assigned_inactive_name,
                description="never assigned inactive probe",
                source="custom",
                available=False,
            )
        )
        await session.commit()
    await _seed_active_tool(database, active_tool_id, active_tool_name)
    await _seed_active_tool(database, disabled_tool_id, disabled_tool_name)

    try:
        await replace_agent_tools(database, agent_id, [str(active_tool_id), str(disabled_tool_id)])
        assert await _assignment(database, agent_id, disabled_tool_name) == (True, USER_ASSIGNMENT_SOURCE)

        # Disable the assigned tool at the catalog level.
        async with database.async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET available = false WHERE id = :tool_id"),
                {"tool_id": str(disabled_tool_id)},
            )
            await session.commit()

        # The client hydrates the exact selection (including the disabled-but-assigned
        # tool) and saves it again: the save must not 422, and the tool stays active.
        await replace_agent_tools(database, agent_id, [str(active_tool_id), str(disabled_tool_id)])
        assert await _assignment(database, agent_id, active_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        assert await _assignment(database, agent_id, disabled_tool_name) == (True, USER_ASSIGNMENT_SOURCE)
        async with database.async_session_factory() as session:
            catalog_active = await session.scalar(
                text("SELECT available FROM tools WHERE id = :tool_id"),
                {"tool_id": str(disabled_tool_id)},
            )
        assert catalog_active is False

        # A never-assigned inactive id still fails loudly.
        with pytest.raises(ValueError, match="not found or inactive"):
            await replace_agent_tools(database, agent_id, [str(active_tool_id), str(never_assigned_inactive_id)])
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(
                text("DELETE FROM tools WHERE name = ANY(CAST(:tool_names AS text[]))"),
                {"tool_names": [active_tool_name, disabled_tool_name, never_assigned_inactive_name]},
            )
            await session.commit()
        await database.close()


async def test_archived_tool_link_is_hidden_and_reassigning_restores_the_row(
    _legacy_lifecycle_database, processing_tool_catalog
) -> None:
    """Fails when a tool link removed through the catalog (which sets ``archived_at``) still reaches a reader, when
    assigning the tool again does not restore the same row with its overrides, or when the legacy ``is_active`` stops
    following ``archived_at`` (CQ-093)."""
    database = _legacy_lifecycle_database
    suffix = uuid4().hex
    agent_id = f"archived-tool-link-{suffix}"
    tool_id = uuid4()
    tool_name = f"archived_tool_link_{suffix}"
    tool = str(tool_id)
    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"ArchivedToolLink{suffix}", is_system_agent=False))
        await session.commit()
    await _seed_active_tool(database, tool_id, tool_name)

    async def readers() -> list[object]:
        assignments = (await get_active_agent_tool_assignments(database, [agent_id]))[agent_id]
        refs = await AgentAssignmentStore(database).get_agent_refs_by_tool([tool])
        return [
            tool in assignments.tool_ids,
            tool_name in await AgentAssignmentStore(database).get_agent_tool_configs(agent_id),
            [ref.id for ref in refs.get(tool, [])] == [agent_id],
        ]

    async def stored() -> tuple[bool, bool, object, object]:
        async with database.async_session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT archived_at IS NULL AS live, is_active, created_at, config FROM agent_tools "
                        "WHERE agent_id = :agent_id AND tool_id = CAST(:tool_id AS uuid)"
                    ),
                    {"agent_id": agent_id, "tool_id": tool},
                )
            ).one()
        return row.live, row.is_active, row.created_at, row.config

    try:
        assert await AgentCatalogStore(database).assign_tool_to_agent(
            agent_id, tool, overrides={"require_approval": True}
        )
        assert await readers() == [True, True, True]
        live, legacy, created_at, config = await stored()
        assert (live, legacy, config) == (True, True, {"require_approval": True})

        assert await AgentCatalogStore(database).unassign_tool_from_agent(agent_id, tool)
        assert await readers() == [False, False, False]
        # Removal converges requirement grants; the count is taken after it so only this link differs below.
        archived_count = (await get_active_agent_tool_counts(database, [agent_id]))[agent_id]
        assert (await stored())[:2] == (False, False)

        assert await AgentCatalogStore(database).assign_tool_to_agent(agent_id, tool)
        assert await readers() == [True, True, True]
        assert (await get_active_agent_tool_counts(database, [agent_id]))[agent_id] == archived_count + 1
        assert await stored() == (True, True, created_at, {"require_approval": True})
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE id = :tool_id"), {"tool_id": tool_id})
            await session.commit()
