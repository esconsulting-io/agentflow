"""Shared templates retain scope ownership and render for each consuming agent."""

import os
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
import agentflow_core.app.endpoints.prompt_blocks as endpoints
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Agent, PromptBlock, PromptConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.prompts import db_blocks
from agentflow_core.prompts.user_templates import render_runtime_prompt_block_bodies
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("scope_type", ["tenant", "hq", "account"])
async def test_shared_template_create_update_and_scoped_runtime_render(monkeypatch, scope_type):
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    name, tenant = f"template_{suffix}", f"template_tenant_{suffix}"
    agent_ids = [f"template_agent_{suffix}_{index}" for index in range(2)]
    # A tenant-scope caller has no selection; hq and account sit below the directory root.
    path = []
    if scope_type != "tenant":
        path.append({"provider": "test", "scopeType": "tenant", "scopeId": "tenant"})
        path.append({"provider": "test", "scopeType": "hq", "scopeId": "hq-a"})
    if scope_type == "account":
        path.append({"provider": "test", "scopeType": "account", "scopeId": "account-a"})
    owner = (
        None
        if scope_type == "tenant"
        else {"provider": "test", "scope_type": scope_type, "scope_id": path[-1]["scopeId"]}
    )
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|shared-template"),
        tenant_name=tenant,
        token_scopes=["agentflow:admin"],
    ).model_copy(update={"runtime_provider": "test" if path else None, "runtime_scope_path": tuple(path)})
    token = current_auth_principal.set(principal)

    async def get_database():
        return database

    async def rendered_bodies(agent_id):
        rows = await db_blocks.load_db_prompt_blocks(owner_agent_id=agent_id)
        payloads = db_blocks.runtime_db_prompt_blocks(rows, prompt_config={"block_ids": [name]})
        rendered = render_runtime_prompt_block_bodies(
            payloads,
            rendered_overrides={},
            agent_name=agent_id,
            request_context=RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT),
        )
        return [payload.body for payload in rendered]

    monkeypatch.setattr(endpoints, "get_database", get_database)
    monkeypatch.setattr(endpoints, "record_catalog_mutation", AsyncMock())
    monkeypatch.setattr(db_blocks, "get_database", get_database)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(endpoints.router, prefix="/api/v1")
    app.dependency_overrides[endpoints._require_scoped_prompt_block_admin] = lambda: principal
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/v1/prompt-blocks",
                json={"name": name, "type": "dynamic", "body": "Guidance for {{ agent_name }}."},
            )
            assert response.status_code == 201, response.text
            assert response.json()["type"] == "dynamic"
            assert response.json()["owner_scope"] == owner
            row = await PromptStore(database).get_prompt_block(name)
            assert row is not None and row.owner_agent_id is None
            assert row.owner_scope == owner
            assert row.body == "Guidance for {{ agent_name }}."

            for agent_id in agent_ids:
                await AgentCatalogStore(database).create_agent(
                    AgentConfig(id=agent_id, name=agent_id, is_system_agent=False)
                )
            async with database.async_session_factory() as session:
                session.add_all(
                    [PromptConfig(agent_id=agent_id, user_id=None, block_ids=[name]) for agent_id in agent_ids]
                )
                await session.commit()
            for agent_id in agent_ids:
                assert await rendered_bodies(agent_id) == [f"Guidance for {agent_id}."]

            updated = await client.patch(
                f"/api/v1/prompt-blocks/{name}",
                json={"body": "Updated for {{ agent_name }}.", "expected_revision": 1},
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["revision"] == 2
            assert (await PromptStore(database).get_prompt_block(name)).body == "Updated for {{ agent_name }}."
            for agent_id in agent_ids:
                assert await rendered_bodies(agent_id) == [f"Updated for {agent_id}."]
            exported = await client.get(f"/api/v1/prompt-blocks/{name}/export")
            assert exported.status_code == 200, exported.text
            document = exported.json()
            assert document["body"] == "Updated for {{ agent_name }}."
            assert not {"owner_scope", "revision", "created_by", "owner_agent_id"} & document.keys()
            document["name"] = f"copy_{suffix}"
            copied = await client.post("/api/v1/prompt-blocks", json=document)
            assert copied.status_code == 201, copied.text
            assert copied.json()["owner_scope"] == owner
            readback = await client.get(f"/api/v1/prompt-blocks/copy_{suffix}/export")
            assert readback.json() == document
            rejected = await client.patch(
                f"/api/v1/prompt-blocks/{name}",
                json={"body": "{{ agent_name.upper() }}", "expected_revision": 2},
            )
            assert rejected.status_code == 422, rejected.text
            assert (await PromptStore(database).get_prompt_block(name)).revision == 2
            rejected_create = await client.post(
                "/api/v1/prompt-blocks",
                json={"name": f"bad_{suffix}", "type": "dynamic", "body": "{{ unknown_input }}"},
            )
            assert rejected_create.status_code == 422, rejected_create.text
            assert await PromptStore(database).get_prompt_block(f"bad_{suffix}") is None

            if scope_type != "tenant":
                sibling_path = (
                    [path[0], {"provider": "test", "scopeType": "hq", "scopeId": "hq-b"}]
                    if scope_type == "hq"
                    else [*path[:2], {"provider": "test", "scopeType": "account", "scopeId": "account-b"}]
                )
                principal = principal.model_copy(update={"runtime_scope_path": tuple(sibling_path)})
                assert (await client.get(f"/api/v1/prompt-blocks/{name}")).status_code == 404
                assert (await client.get(f"/api/v1/prompt-blocks/{name}/export")).status_code == 404
    finally:
        current_auth_principal.reset(token)
        async with database.async_session_factory() as session:
            await session.execute(sa.delete(Agent).where(Agent.id.in_(agent_ids)))
            await session.execute(
                sa.delete(PromptBlock).where(PromptBlock.name.in_([name, f"bad_{suffix}", f"copy_{suffix}"]))
            )
            await session.commit()
        await database.close()
