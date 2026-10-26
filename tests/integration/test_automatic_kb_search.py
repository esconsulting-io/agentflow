"""Durable search preferences preserve canonical retrieval modes and KB assignments."""

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from app.endpoints import management
from app.endpoints.shared import AgentConfigUpdate
from framework.agents.agent import Agent
from framework.database.connection import get_database, parse_database_url
from framework.database.migration_models import AgentKnowledgeBases, KnowledgeBaseModel
from framework.models.agent_models import AgentConfig
from framework.models.kb_retrieval_options import KBRetrievalOptions

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_preferences_migration_preserves_existing_modes_and_defaults(requires_database, monkeypatch):
    migration = importlib.import_module("migrations.versions.0264_agent_kb_retrieval_options")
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


async def test_config_patch_round_trips_without_replacing_kb_assignments(processing_tenant, monkeypatch):
    db = await get_database()
    agent_id = str(uuid4())
    created = await db.create_agent(AgentConfig(id=agent_id, name=f"AutoKb{uuid4().hex[:8]}", is_system_agent=False))
    assert created.retrieval_mode == "both"
    kb_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(KnowledgeBaseModel(id=kb_id, name="Policies", config={}, is_public=True))
        await session.flush()
        session.add(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=kb_id))
        await session.commit()

    async def load_runtime(target_agent_id):
        runtime = Agent(config=await db.get_agent(target_agent_id))
        runtime._db_agent_id = target_agent_id
        return runtime

    monkeypatch.setattr(management, "get_agent_by_id", load_runtime)
    # Deliberately forbid assignment replacement: a settings-only PATCH must never touch tool/KB resources.
    original_replace = db.replace_agent_assignments_in_session

    async def forbid_resource_changes(session, target_agent_id, **resources):
        assert all(value is None for key, value in resources.items() if key.endswith("_ids"))
        return await original_replace(session, target_agent_id, **resources)

    monkeypatch.setattr(db, "replace_agent_assignments_in_session", forbid_resource_changes)
    for mode in ("automatic", "tool_calls", "both"):
        await management._apply_agent_config_updates(agent_id, AgentConfigUpdate(retrieval_mode=mode))
        preferences = KBRetrievalOptions(limit=3, neighboring_chunks_count=2, search_type="keyword")
        response = await management._apply_agent_config_updates(
            agent_id, AgentConfigUpdate(kb_retrieval_options=preferences)
        )
        persisted = await db.get_agent(agent_id)
        assert response.retrieval_mode == persisted.retrieval_mode == mode
        assert response.kb_retrieval_options == persisted.kb_retrieval_options == preferences
        assert response.kb_ids == [str(kb_id)]
        assert await db.get_knowledge_bases(agent_id) == [str(kb_id)]
