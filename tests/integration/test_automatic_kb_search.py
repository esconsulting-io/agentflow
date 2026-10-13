"""Default-off migration and durable agent settings, without changing KB assignments."""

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

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_migration_defaults_existing_and_new_agents_off(requires_database, monkeypatch):
    migration = importlib.import_module("migrations.versions.0255_automatic_kb_search")
    sync_url = parse_database_url(requires_database).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(sync_url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TEMP TABLE agents (id text PRIMARY KEY)"))
            connection.execute(sa.text("INSERT INTO agents VALUES ('existing')"))
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            connection.execute(sa.text("INSERT INTO agents (id) VALUES ('new')"))
            assert connection.execute(sa.text("SELECT id, automatic_kb_search FROM agents ORDER BY id")).all() == [
                ("existing", False),
                ("new", False),
            ]
            with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
                connection.execute(sa.text("UPDATE agents SET automatic_kb_search = NULL WHERE id = 'existing'"))
            migration.downgrade()
            assert connection.execute(sa.text("SELECT id FROM agents ORDER BY id")).scalars().all() == [
                "existing",
                "new",
            ]
    finally:
        engine.dispose()


async def test_config_patch_round_trips_without_replacing_kb_assignments(processing_tenant, monkeypatch):
    db = await get_database()
    agent_id = str(uuid4())
    created = await db.create_agent(AgentConfig(id=agent_id, name=f"AutoKb{uuid4().hex[:8]}", is_system_agent=False))
    assert created.automatic_kb_search is False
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
    for enabled in (True, False):
        response = await management._apply_agent_config_updates(
            agent_id, AgentConfigUpdate(automatic_kb_search=enabled)
        )
        assert response.automatic_kb_search is enabled
        persisted = await db.get_agent(agent_id)
        assert persisted.automatic_kb_search is enabled
        assert response.kb_ids == [str(kb_id)]
        assert await db.get_knowledge_bases(agent_id) == [str(kb_id)]
