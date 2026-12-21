"""Durable search preferences preserve canonical retrieval modes and KB assignments."""

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.agents.configuration_service import AgentConfigurationService
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import get_database, parse_database_url
from framework.database.migration_models import Agent as AgentModel, AgentKnowledgeBases, KnowledgeBaseModel
from framework.knowledge.kb_retrieval_options import KBRetrievalOptions
from framework.models.agent_models import AgentConfig
from tests.fixtures.knowledge_bases import stored_config

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_preferences_migration_preserves_existing_modes_and_defaults(requires_database, monkeypatch):
    migration = importlib.import_module("agentflow_core.migrations.versions.0281_agent_kb_retrieval_options")
    sync_url = parse_database_url(requires_database).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("CREATE TEMP TABLE agents (id text PRIMARY KEY, retrieval_mode text NOT NULL DEFAULT 'both')")
            )
            connection.execute(sa.text("INSERT INTO agents VALUES ('existing', 'tool_calls')"))
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            connection.execute(sa.text("INSERT INTO agents (id) VALUES ('new')"))
            assert connection.execute(
                sa.text("SELECT id, retrieval_mode, kb_retrieval_options FROM agents ORDER BY id")
            ).all() == [("existing", "tool_calls", {}), ("new", "both", {})]
            with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
                connection.execute(sa.text("UPDATE agents SET kb_retrieval_options = NULL WHERE id = 'existing'"))
            migration.downgrade()
            assert connection.execute(sa.text("SELECT id, retrieval_mode FROM agents ORDER BY id")).all() == [
                ("existing", "tool_calls"),
                ("new", "both"),
            ]
    finally:
        engine.dispose()


async def test_agent_update_round_trips_without_replacing_kb_assignments(processing_tool_catalog, monkeypatch):
    db = await get_database()
    agent_id = str(uuid4())
    created = await AgentCatalogStore(db).create_agent(
        AgentConfig(id=agent_id, name=f"AutoKb{uuid4().hex[:8]}", is_system_agent=False)
    )
    assert created.retrieval_mode == "tool_calls"
    kb_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(KnowledgeBaseModel(id=kb_id, name="Policies", config=stored_config(), is_public=True))
        await session.flush()
        session.add(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=kb_id))
        await session.commit()

    # Deliberately forbid assignment replacement: a settings-only PATCH must never touch tool/KB resources.
    original_replace = AgentCatalogStore.replace_agent_assignments_in_session

    async def forbid_resource_changes(store, session, target_agent_id, **resources):
        assert all(value is None for key, value in resources.items() if key.endswith("_ids"))
        return await original_replace(store, session, target_agent_id, **resources)

    monkeypatch.setattr(AgentCatalogStore, "replace_agent_assignments_in_session", forbid_resource_changes)
    try:
        for mode in ("automatic", "tool_calls", "both"):
            await AgentConfigurationService.update_agent(agent_id, {"retrieval_mode": mode})
            preferences = KBRetrievalOptions(limit=3, neighboring_chunks_count=2, search_type="keyword")
            response = await AgentConfigurationService.update_agent(
                agent_id, {"kb_retrieval_options": preferences.model_dump()}
            )
            persisted = await AgentDefinitionStore(db).get_agent(agent_id)
            assert response is not None and persisted is not None
            assert response.retrieval_mode == persisted.retrieval_mode == mode
            assert response.kb_retrieval_options == persisted.kb_retrieval_options == preferences
            assert await AgentAssignmentStore(db).get_knowledge_bases(agent_id) == [str(kb_id)]
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(AgentModel).where(AgentModel.id == agent_id))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id))
            await session.commit()


async def test_default_kb_scope_reads_are_bounded_and_keep_child_assignments_independent(processing_tool_catalog):
    from app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
    from framework.context.tool_context import (
        bind_resource_scopes_from_request_context,
        clear_context,
        get_knowledge_bases,
        set_knowledge_bases,
    )
    from framework.database.connection import get_current_tenant
    from framework.execution.runtime_context import RuntimeContext
    from framework.prompts.builtins.dynamic.available_knowledge_bases.PROMPT import render
    from framework.prompts.errors import PromptBlockEmpty
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    db = await get_database()
    parent_id, child_id, child_kb_id = str(uuid4()), str(uuid4()), uuid4()
    user_id = canonical_test_user_id("default-kb-scope-reader")
    public_kbs = [
        KnowledgeBaseModel(id=uuid4(), name=f"Readable knowledge {i}", config=stored_config(), is_public=True)
        for i in range(50)
    ]
    private_kb = KnowledgeBaseModel(
        id=uuid4(),
        name="Another user's private knowledge",
        config=stored_config(),
        is_public=False,
        created_by_user_id=canonical_test_user_id("another-kb-scope-reader"),
    )
    async with db.async_session_factory() as session:
        session.add_all(
            [
                AgentModel(id=parent_id, name=f"ScopeParent{parent_id}", is_system_agent=False),
                AgentModel(id=child_id, name=f"ScopeChild{child_id}", is_system_agent=False),
                KnowledgeBaseModel(
                    id=child_kb_id, name=f"Child knowledge {child_kb_id}", config=stored_config(), is_public=True
                ),
                private_kb,
                *public_kbs,
            ]
        )
        await session.commit()
    await AgentCatalogStore(db).assign_knowledge_base(child_id, str(child_kb_id))
    async with db.async_session_factory() as session:
        session.add(AgentKnowledgeBases(agent_id=parent_id, knowledge_base_id=private_kb.id))
        await session.commit()
    principal = set_full_context_fixture(None, get_current_tenant(), user_id, agent_id=parent_id)
    checkouts, statements = [], []

    def checkout(*_args):
        checkouts.append(1)

    def query(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async def measure(call):
        checkouts.clear()
        statements.clear()
        sa.event.listen(db.engine.sync_engine, "checkout", checkout)
        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", query)
        try:
            return await call()
        finally:
            sa.event.remove(db.engine.sync_engine, "checkout", checkout)
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", query)

    try:
        previous_count = 0
        for count in (0, 1, 50):
            async with db.async_session_factory() as session:
                session.add_all(
                    [
                        AgentKnowledgeBases(agent_id=parent_id, knowledge_base_id=kb.id)
                        for kb in public_kbs[previous_count:count]
                    ]
                )
                await session.commit()
            previous_count = count
            allowed = await measure(
                lambda: resolve_requested_agent_knowledge_base_scope(
                    db=db,
                    agent_db_id=parent_id,
                    agent_name=f"ScopeParent{parent_id}",
                    requested_kb_ids=None,
                    current_user=principal,
                    resolve_default_catalog=True,
                )
            )
            assert set(allowed) == {str(kb.id) for kb in public_kbs[:count]}
            assert str(private_kb.id) not in allowed
            # One assignment read, then one visibility projection when assigned ids exist.
            assert len(checkouts) == len(statements) == (1 if count == 0 else 2)
            assert "JOIN agent_knowledge_bases" in statements[0]
            if count == 0:
                set_knowledge_bases(allowed)
                with pytest.raises(PromptBlockEmpty):
                    await measure(render)
                assert checkouts == statements == []

        # An omitted caller ceiling lets the child use its own live assignments.
        child_context = RuntimeContext(memory_enabled=True, knowledge_bases=None).for_child_agent()
        set_full_context_fixture(None, get_current_tenant(), user_id, agent_id=child_id)
        bind_resource_scopes_from_request_context(child_context)
        assert get_knowledge_bases() is None
        child_catalog = await measure(render)
        assert str(child_kb_id) in child_catalog
        assert all(str(kb.id) not in child_catalog for kb in public_kbs)
        assert len(checkouts) == len(statements) == 1

        set_knowledge_bases([str(child_kb_id)])
        assert str(child_kb_id) in await measure(render)
        assert len(checkouts) == len(statements) == 1

        set_knowledge_bases([])
        with pytest.raises(PromptBlockEmpty):
            await measure(render)
        assert checkouts == statements == []
    finally:
        clear_context()
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(AgentModel).where(AgentModel.id.in_([parent_id, child_id])))
            await session.execute(
                sa.delete(KnowledgeBaseModel).where(
                    KnowledgeBaseModel.id.in_([child_kb_id, private_kb.id, *(kb.id for kb in public_kbs)])
                )
            )
            await session.commit()


async def test_live_prompt_catalog_matches_run_access_under_selection_and_execution_ceiling(processing_tool_catalog):
    """The advertised catalog and retrieval share assignment, privacy, availability and execution ceilings."""
    from framework.context.tool_context import clear_context, set_knowledge_base_scope, set_knowledge_bases
    from framework.database.connection import get_current_tenant
    from framework.knowledge.run_access import readable_run_knowledge_bases
    from framework.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
    from framework.prompts.builtins.dynamic.available_knowledge_bases.PROMPT import _list_readable_knowledge_bases
    from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

    db = await get_database()
    agent_id = str(uuid4())
    user_id = canonical_test_user_id(f"catalog-parity-{agent_id}")
    rows = [
        KnowledgeBaseModel(id=uuid4(), name=f"{agent_id}-public", config=stored_config(), is_public=True),
        KnowledgeBaseModel(id=uuid4(), name=f"{agent_id}-owned", config=stored_config(), created_by_user_id=user_id),
        KnowledgeBaseModel(id=uuid4(), name=f"{agent_id}-private", config=stored_config()),
        KnowledgeBaseModel(
            id=uuid4(), name=f"{agent_id}-unavailable", config=stored_config(), is_public=True, available=False
        ),
        KnowledgeBaseModel(id=uuid4(), name=f"{agent_id}-unassigned", config=stored_config(), is_public=True),
    ]
    async with db.async_session_factory() as session:
        session.add(AgentModel(id=agent_id, name=f"CatalogParity{agent_id}", is_system_agent=False))
        session.add_all(rows)
        await session.flush()
        session.add_all(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=row.id) for row in rows[:-1])
        await session.commit()
    try:
        set_full_context_fixture(None, get_current_tenant(), user_id, agent_id=agent_id)
        all_ids = [str(row.id) for row in rows]
        set_knowledge_bases(all_ids)
        for allowed in ({str(rows[0].id), str(rows[1].id)}, {str(rows[1].id)}):
            set_knowledge_base_scope(
                KnowledgeBaseScopeProjection(
                    authority=KnowledgeBaseScopeAuthority(), effective_kb_ids=frozenset(allowed), exact_projection=True
                )
            )
            advertised = await _list_readable_knowledge_bases(db=db, agent_id=agent_id, scope=all_ids)
            readable = await readable_run_knowledge_bases(all_ids, agent_id=agent_id)
            assert {entry.id for entry in advertised} == {str(entry.id) for entry in readable} == allowed
            assert [entry.name for entry in advertised] == sorted(row.name for row in rows if str(row.id) in allowed)
        # A wider requested selection cannot undo the run's explicit narrower selection.
        set_knowledge_base_scope(None)
        set_knowledge_bases([str(rows[0].id)])
        assert [
            entry.id for entry in await _list_readable_knowledge_bases(db=db, agent_id=agent_id, scope=all_ids)
        ] == [str(rows[0].id)]
    finally:
        clear_context()
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(AgentModel).where(AgentModel.id == agent_id))
            await session.execute(
                sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id.in_([row.id for row in rows]))
            )
            await session.commit()
