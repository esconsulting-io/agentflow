"""Default resource grants: an unknown agent is a code error, an absent agent row is tenant state.

An extension artifact default that names an agent no implementation registers
fails tenant bootstrap before any write. A registered agent without a usable
row in this tenant (here, a tenant agent holds its name) only skips that
agent's grants, with a warning, while every other grant lands.

Real Postgres; skipped without DATABASE_URL. Each test owns a freshly migrated
tenant database because bootstrap writes and prunes the whole system catalog.
"""

from __future__ import annotations

from unittest.mock import Mock
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.artifacts.defaults import artifact_id_for
from agentflow_core.bootstrap import tenant_bootstrap
from agentflow_core.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
from agentflow_core.database.connection import get_database
from agentflow_core.extensions.contributions import extension_contribution_registry

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
]


@pytest.fixture
def contributions():
    snapshot = extension_contribution_registry.snapshot()
    try:
        yield extension_contribution_registry
    finally:
        extension_contribution_registry.restore(snapshot)


@pytest.mark.usefixtures("owned_tenant")
async def test_artifact_default_for_an_unregistered_agent_fails_bootstrap_before_any_write(contributions):
    contributions.register_agent_artifact_defaults("NoSuchAgent", ["saved_file"])
    db = await get_database()

    with pytest.raises(TenantBootstrapError) as excinfo:
        await bootstrap_tenant(db)

    assert excinfo.value.step == "code definitions"
    assert "unknown_agents=['NoSuchAgent']" in str(excinfo.value)
    async with db.async_session_factory() as session:
        assert await session.scalar(sa.text("SELECT count(*) FROM agents")) == 0


@pytest.mark.usefixtures("owned_tenant")
async def test_grants_for_an_agent_without_a_tenant_row_are_skipped_and_the_rest_land(contributions, monkeypatch):
    contributions.register_agent_artifact_defaults("MainAgent", ["saved_file"])
    contributions.register_agent_artifact_defaults("ResearchAgent", ["python_execution_result"])
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "INSERT INTO agents (id, name, description, is_system_agent, archived_at) VALUES (:id, "
                "'ResearchAgent', 'Tenant research agent', false, NULL)"
            ),
            {"id": str(uuid.uuid4())},
        )
        await session.commit()
    warning = Mock(wraps=tenant_bootstrap.logger.warning)
    monkeypatch.setattr(tenant_bootstrap.logger, "warning", warning)

    await bootstrap_tenant(db)

    skipped = [
        call.kwargs["data"]
        for call in warning.call_args_list
        if call.kwargs.get("event") == "tenant_bootstrap.default_grant_agents_absent"
    ]
    assert skipped == [{"kind": "artifact", "agent_names": ["ResearchAgent"]}]
    async with db.async_session_factory() as session:
        granted = (
            await session.execute(
                sa.text(
                    "SELECT agents.name, (agent_artifacts.archived_at IS NULL) AS is_active FROM agent_artifacts "
                    "JOIN agents ON agents.id = agent_artifacts.agent_id WHERE agent_artifacts.artifact_id = "
                    "ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": [artifact_id_for("saved_file"), artifact_id_for("python_execution_result")]},
            )
        ).all()
    assert [tuple(row) for row in granted] == [("MainAgent", True)]


@pytest.mark.usefixtures("owned_tenant")
async def test_inline_defaults_reach_legacy_agents_but_preserve_removals_and_new_empty_selections():
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("""
            INSERT INTO agents (id, name, description, is_system_agent, created_at)
            VALUES ('legacy-agent', 'Legacy', 'Before visuals', false, now() - interval '1 year')
        """),
        )
        await session.commit()
    await bootstrap_tenant(db)
    query = sa.text("""
        SELECT a.name, v.name FROM agents a JOIN agent_artifacts j ON j.agent_id = a.id
        JOIN artifacts v ON v.id = j.artifact_id
        WHERE a.name IN ('MainAgent', 'ResearchAgent', 'DefaultSubAgent', 'Legacy', 'Empty', 'Previous')
          AND v.name IN ('chart', 'table') AND j.archived_at IS NULL
    """)
    expected = {
        (agent, visual)
        for agent in ("MainAgent", "ResearchAgent", "DefaultSubAgent", "Legacy")
        for visual in ("chart", "table")
    }
    async with db.async_session_factory() as session:
        assert set(await session.execute(query)) == expected
        await session.execute(
            sa.text("""
            UPDATE agent_artifacts SET archived_at = now(), assignment_source = 'user'
            WHERE agent_id = (SELECT id FROM agents WHERE name = 'Legacy')
              AND artifact_id = (SELECT id FROM artifacts WHERE name = 'chart')
        """)
        )
        await session.execute(
            sa.text("""
            INSERT INTO agents (id, name, description, is_system_agent)
            VALUES (:id, 'Empty', 'Created without visuals', false)
        """),
            {"id": str(uuid.uuid4())},
        )
        await session.execute(
            sa.text("""
            INSERT INTO agents (id, name, is_system_agent) VALUES ('previous', 'Previous', false)
        """)
        )
        await session.execute(
            sa.text("""
            INSERT INTO agent_artifacts (agent_id, artifact_id)
            SELECT 'previous', id FROM artifacts WHERE name IN ('html_canvas', 'report', 'spreadsheet')
        """)
        )
        expected.update({("Previous", "chart"), ("Previous", "table")})
        await session.commit()
    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        assert set(await session.execute(query)) == expected - {("Legacy", "chart")}
