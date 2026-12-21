"""New-agent policy and saved-mode preservation, without paid provider calls."""

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.agents.configuration_service import AgentConfigurationService
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.database.connection import get_database
from tests.integration.test_agent_definition_history import create, history_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_new_api_service_defaults_and_saved_modes_survive_updates_and_bootstrap(history_api):  # noqa: F811
    client, owner, _actors = history_api
    created = await create(client)
    assert created["retrieval_mode"] == "tool_calls"
    configured = await create(client, retrieval_mode="automatic")
    response = await client.patch(f"/api/v1/agents/{configured['id']}", json={"description": "Updated description"})
    assert response.status_code == 200, response.text
    assert response.json()["retrieval_mode"] == "automatic"
    direct = await AgentConfigurationService.create_agent(
        user_id=owner.user_id,
        name=f"Default{uuid4().hex}",
        description="Internal supported creation",
        parent_ids=[],
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
    )
    assert direct.retrieval_mode == "tool_calls"
    db = await get_database()
    main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    await AgentCatalogStore(db).update_agent(main.id, {"retrieval_mode": "both"})
    await bootstrap_tenant(db)
    assert (await AgentDefinitionStore(db).get_agent(main.id)).retrieval_mode == "both"
    assert (await AgentDefinitionStore(db).get_agent(configured["id"])).retrieval_mode == "automatic"


async def test_default_migration_preserves_all_saved_modes_and_changes_only_future_omissions(processing_tenant):
    migration = importlib.import_module("agentflow_core.migrations.versions.0415_new_agent_retrieval_default")
    db = await get_database()
    engine = sa.create_engine(db.engine.url.set(drivername="postgresql+psycopg"))
    schema = f"retrieval_default_{uuid4().hex}"
    try:
        with engine.begin() as connection:
            connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(
                sa.text(f'''CREATE TABLE "{schema}".agents (
              id text PRIMARY KEY, retrieval_mode varchar(16) NOT NULL DEFAULT 'both')''')
            )
            connection.execute(
                sa.text(f'''INSERT INTO "{schema}".agents VALUES
              ('saved-both','both'),('saved-auto','automatic'),('saved-tool','tool_calls')''')
            )
        with engine.begin() as connection:
            connection.execute(sa.text(f'SET LOCAL search_path="{schema}",public'))
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                migration.upgrade()
            connection.execute(sa.text("INSERT INTO agents(id) VALUES ('new')"))
            assert dict(connection.execute(sa.text("SELECT id,retrieval_mode FROM agents")).all()) == {
                "saved-both": "both",
                "saved-auto": "automatic",
                "saved-tool": "tool_calls",
                "new": "tool_calls",
            }
            with Operations.context(context):
                migration.downgrade()
            connection.execute(sa.text("INSERT INTO agents(id) VALUES ('rollback-new')"))
            assert connection.scalar(sa.text("SELECT retrieval_mode FROM agents WHERE id='rollback-new'")) == "both"
            assert connection.scalar(sa.text("SELECT retrieval_mode FROM agents WHERE id='new'")) == "tool_calls"
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
