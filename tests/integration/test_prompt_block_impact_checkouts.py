"""The impact request keeps one checkout as saved references grow."""

import os
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
import agentflow_core.app.endpoints.prompt_blocks as endpoints
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Agent, PromptBlock, PromptConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_impact_uses_one_checkout_at_one_and_twenty_references_and_authorizes_before_usage(monkeypatch):
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    name = f"impact_{suffix}"
    agent_ids = [f"impact_agent_{suffix}_{index}" for index in range(20)]
    checkouts, statements = [], []

    async def get_database():
        return database

    def checkout(*_args):
        checkouts.append(True)

    def statement(_connection, _cursor, sql, _parameters, _context, _many):
        statements.append(sql)

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(endpoints.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|impact-checkout"), tenant_name="contoso", token_scopes=["agentflow:admin"]
    )
    app.dependency_overrides[endpoints._require_scoped_prompt_block_admin] = lambda: principal
    monkeypatch.setattr(endpoints, "get_database", get_database)
    sa.event.listen(database.engine.sync_engine.pool, "checkout", checkout)
    sa.event.listen(database.engine.sync_engine, "before_cursor_execute", statement)
    try:
        await PromptStore(database).create_prompt_block(
            name=name,
            description="Impact test",
            message="system",
            block_type="static",
            mode="cached",
            scope="conversation",
            tags=[],
            order=None,
            ttl=None,
            agents=[],
            body="Test body",
            available=True,
            created_by_user_id=None,
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for count, new_ids in [(1, agent_ids[:1]), (20, agent_ids[1:])]:
                for agent_id in new_ids:
                    await AgentCatalogStore(database).create_agent(
                        AgentConfig(id=agent_id, name=agent_id, is_system_agent=False)
                    )
                async with database.async_session_factory() as session:
                    session.add_all(
                        [PromptConfig(agent_id=agent_id, user_id=None, block_ids=[name]) for agent_id in new_ids]
                    )
                    await session.commit()
                checkouts.clear()
                statements.clear()
                response = await client.get(f"/api/v1/prompt-blocks/{name}/impact")
                assert response.status_code == 200, response.text
                assert len(response.json()["agents"]) == count
                assert response.json()["can_delete"] is False
                assert len(checkouts) == 1
                assert len(statements) == 2

            # An owned-row request must not silently fall back to the shared row.
            response = await client.get(f"/api/v1/prompt-blocks/{name}/impact?owner_agent_id={agent_ids[0]}")
            assert response.status_code == 404
            await PromptStore(database).create_prompt_block(
                name=name,
                description="Private copy",
                message="system",
                block_type="static",
                mode="cached",
                scope="conversation",
                tags=[],
                order=None,
                ttl=None,
                agents=[],
                body="Private test body",
                available=True,
                created_by_user_id=None,
                owner_agent_id=agent_ids[0],
            )
            checkouts.clear()
            statements.clear()
            response = await client.get(f"/api/v1/prompt-blocks/{name}/impact?owner_agent_id={agent_ids[0]}")
            assert response.status_code == 200, response.text
            assert [agent["id"] for agent in response.json()["agents"]] == [agent_ids[0]]
            assert len(checkouts) == 1
            assert len(statements) == 2

            async with database.async_session_factory() as session:
                await session.execute(
                    sa.update(PromptBlock)
                    .where(PromptBlock.name == name)
                    .values(owner_scope={"provider": "test", "scope_type": "hq", "scope_id": "hq-a"})
                )
                await session.commit()
            checkouts.clear()
            statements.clear()
            response = await client.get(f"/api/v1/prompt-blocks/{name}/impact")
            assert response.status_code == 404
            assert len(checkouts) == 1
            assert len(statements) == 1  # No reference enumeration for an inaccessible block.
            principal = principal.model_copy(
                update={
                    "runtime_provider": "test",
                    "runtime_scope_path": (
                        {"provider": "test", "scopeType": "tenant", "scopeId": "tenant"},
                        {"provider": "test", "scopeType": "hq", "scopeId": "hq-a"},
                        {"provider": "test", "scopeType": "account", "scopeId": "account-a"},
                    ),
                }
            )
            checkouts.clear()
            statements.clear()
            response = await client.get(f"/api/v1/prompt-blocks/{name}/impact")
            assert response.status_code == 403
            assert len(checkouts) == 1
            assert len(statements) == 1  # Inherited readers cannot enumerate references either.
    finally:
        sa.event.remove(database.engine.sync_engine.pool, "checkout", checkout)
        sa.event.remove(database.engine.sync_engine, "before_cursor_execute", statement)
        async with database.async_session_factory() as session:
            await session.execute(sa.delete(Agent).where(Agent.id.in_(agent_ids)))
            await session.execute(sa.delete(PromptBlock).where(PromptBlock.name == name))
            await session.commit()
        await database.close()
