"""Database-backed lifecycle contract for tenant-defined API integrations."""

from __future__ import annotations

import os
import re
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Agent
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.extensions import register_catalog_exposure_policy
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.integrations import custom_api_catalog
from agentflow_core.tools import custom_api_service
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def test_custom_api_lifecycle_reconciles_authoritative_agent_assignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    agent_a = f"custom-api-a-{suffix}"
    agent_b = f"custom-api-b-{suffix}"
    slug = f"orders_{suffix}"
    integration_id: str | None = None

    async def fake_get_database() -> PostgreSQLSessionPool:
        return database

    monkeypatch.setattr(custom_api_catalog, "get_database", fake_get_database)
    monkeypatch.setattr(custom_api_service, "get_database", fake_get_database)
    service = custom_api_service.CustomApiIntegrationService()
    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    Agent(id=agent_a, name=f"CustomApiA{suffix}", is_system_agent=False),
                    Agent(id=agent_b, name=f"CustomApiB{suffix}", is_system_agent=False),
                ]
            )
            await session.commit()

        created = await service.create_integration(
            actor_principal_kind="human",
            tenant_id="custom-api-test",
            slug=slug,
            display_name="Orders API",
            description="Read order data.",
            base_url="https://api.example.com/v1",
            test_method="HEAD",
            test_path="/health",
            auth_type="none",
            auth_header_name=None,
            api_key=None,
            operations=[
                {
                    "key": "get_order",
                    "description": "Get one order.",
                    "method": "GET",
                    "path": "/orders/{order_id}",
                    "parameters": [
                        {"name": "order_id", "location": "path", "required": True, "schema": {"type": "string"}}
                    ],
                }
            ],
            agent_ids=[agent_a, agent_b],
            user_id="auth0|custom-api-test",
        )
        integration_id = created.id
        tool_name = f"api_{slug}_get_order"
        assert created.test_method == "HEAD"
        assert created.test_path == "/health"
        by_name = await service.get_runtime_definition("custom-api-test", slug)
        by_id = await service.get_runtime_definition("custom-api-test", integration_id)
        assert by_name == by_id
        assert by_name is not None and by_name.id == integration_id
        assert created.revision == 1
        assert created.tool_bindings == ((tool_name, agent_a), (tool_name, agent_b))

        replaced = await service.replace_operations(
            actor_principal_kind="human",
            tenant_id="custom-api-test",
            integration_id=integration_id,
            expected_revision=1,
            operations=[
                {
                    "key": "get_order",
                    "description": "Get one order by id.",
                    "method": "GET",
                    "path": "/orders/{order_id}",
                    "parameters": [
                        {"name": "order_id", "location": "path", "required": True, "schema": {"type": "string"}}
                    ],
                }
            ],
            agent_ids=[agent_b],
            user_id="auth0|custom-api-test",
        )
        assert replaced is not None
        assert replaced.revision == 2
        assert replaced.tool_bindings == ((tool_name, agent_b),)

        metadata = {
            "tenant_id": "custom-api-test",
            "integration_id": integration_id,
            "display_name": "Orders API",
            "description": "Orders API",
            "base_url": "https://api.example.com/v1",
            "auth_header_name": "X-API-Key",
            "user_id": "auth0|custom-api-test",
        }
        unchanged = await service.update_integration(actor_principal_kind="human", expected_revision=2, **metadata)
        assert unchanged is not None and unchanged.test_path == "/health"
        updated = await service.update_integration(
            actor_principal_kind="human", expected_revision=3, test_path="/ready", **metadata
        )
        assert updated is not None and updated.test_path == "/ready"
        assert updated.test_method == "HEAD"
        with pytest.raises(ValueError):
            await service.update_integration(
                actor_principal_kind="human", expected_revision=4, test_path="//other.example/health", **metadata
            )
        cleared = await service.update_integration(
            actor_principal_kind="human", expected_revision=4, test_path=None, **metadata
        )
        assert cleared is not None and cleared.test_path is None and cleared.revision == 5

        async with database.async_session_factory() as session:
            assignments = (
                await session.execute(
                    text(
                        """
                        SELECT at.agent_id, (at.archived_at IS NULL) AS is_active
                        FROM agent_tools at JOIN tools t ON t.id = at.tool_id
                        WHERE t.name = :tool_name ORDER BY at.agent_id
                        """
                    ),
                    {"tool_name": tool_name},
                )
            ).all()
        assert [(row.agent_id, row.is_active) for row in assignments] == [(agent_a, False), (agent_b, True)]

        assert await service.delete_integration(
            actor_principal_kind="human",
            tenant_id="custom-api-test",
            integration_id=integration_id,
            user_id="auth0|custom-api-test",
        )
        assert await service.get_integration("custom-api-test", integration_id) is None
        async with database.async_session_factory() as session:
            lifecycle = (
                await session.execute(
                    text(
                        """
                        SELECT (t.available AND t.archived_at IS NULL) AS tool_active,
                               bool_or(at.archived_at IS NULL) FILTER (WHERE at.agent_id IS NOT NULL)
                                   AS any_assignment_active
                        FROM tools t LEFT JOIN agent_tools at ON at.tool_id = t.id
                        WHERE t.name = :tool_name GROUP BY t.id
                        """
                    ),
                    {"tool_name": tool_name},
                )
            ).one()
        assert lifecycle.tool_active is False
        assert lifecycle.any_assignment_active is False
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(CAST(:agent_ids AS text[]))"),
                {"agent_ids": [agent_a, agent_b]},
            )
            await session.execute(text("DELETE FROM tools WHERE name LIKE :prefix"), {"prefix": f"api_{slug}_%"})
            if integration_id is not None:
                await session.execute(
                    text("DELETE FROM custom_api_integrations WHERE id = :integration_id"),
                    {"integration_id": UUID(integration_id)},
                )
            await session.commit()
        await database.close()


async def test_custom_api_visible_replacement_preserves_hidden_operation_and_blocks_hidden_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    agent_id = f"custom-api-policy-{suffix}"
    slug = f"policy_{suffix}"
    visible_name = f"api_{slug}_visible"
    hidden_name = f"api_{slug}_hidden"
    rejected_slug = f"rejected_{suffix}"
    rejected_name = f"api_{rejected_slug}_hidden"
    integration_id: str | None = None
    policy_snapshot = extension_contribution_registry.snapshot()

    async def fake_get_database() -> PostgreSQLSessionPool:
        return database

    monkeypatch.setattr(custom_api_catalog, "get_database", fake_get_database)
    monkeypatch.setattr(custom_api_service, "get_database", fake_get_database)
    service = custom_api_service.CustomApiIntegrationService()

    def operation(key: str) -> dict:
        return {
            "key": key,
            "description": f"Run {key}.",
            "method": "GET",
            "path": f"/{key}",
            "parameters": [],
        }

    try:
        async with database.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=f"CustomApiPolicy{suffix}", is_system_agent=False))
            await session.commit()

        created = await service.create_integration(
            actor_principal_kind="human",
            tenant_id="custom-api-policy-test",
            slug=slug,
            display_name="Policy API",
            description="Policy boundary probe.",
            base_url="https://api.example.com/v1",
            auth_type="none",
            auth_header_name=None,
            api_key=None,
            operations=[operation("visible"), operation("hidden")],
            agent_ids=[agent_id],
            user_id="auth0|custom-api-policy-test",
        )
        integration_id = created.id
        register_catalog_exposure_policy("test.catalog", hidden_tools={hidden_name, rejected_name})

        with pytest.raises(ValueError, match="unavailable"):
            await service.create_integration(
                actor_principal_kind="human",
                tenant_id="custom-api-policy-test",
                slug=rejected_slug,
                display_name="Rejected Policy API",
                description="Must not create a hidden tool.",
                base_url="https://api.example.com/v1",
                auth_type="none",
                auth_header_name=None,
                api_key=None,
                operations=[operation("hidden")],
                agent_ids=[agent_id],
                user_id="auth0|custom-api-policy-test",
            )

        replaced = await service.replace_operations(
            actor_principal_kind="human",
            tenant_id="custom-api-policy-test",
            integration_id=integration_id,
            expected_revision=1,
            operations=[operation("visible")],
            agent_ids=[],
            user_id="auth0|custom-api-policy-test",
        )

        assert replaced is not None
        assert (hidden_name, agent_id) in replaced.tool_bindings
        assert (visible_name, agent_id) not in replaced.tool_bindings
        async with database.async_session_factory() as session:
            hidden_state = (
                await session.execute(
                    text(
                        """
                        SELECT (t.available AND t.archived_at IS NULL) AS tool_active,
                            (at.archived_at IS NULL) AS assignment_active
                        FROM tools t JOIN agent_tools at ON at.tool_id = t.id
                        WHERE t.name = :tool_name AND at.agent_id = :agent_id
                        """
                    ),
                    {"tool_name": hidden_name, "agent_id": agent_id},
                )
            ).one()
        assert hidden_state.tool_active is True
        assert hidden_state.assignment_active is True

        with pytest.raises(ValueError, match="unavailable"):
            await service.replace_operations(
                actor_principal_kind="human",
                tenant_id="custom-api-policy-test",
                integration_id=integration_id,
                expected_revision=2,
                operations=[operation("visible"), operation("hidden")],
                agent_ids=[agent_id],
                user_id="auth0|custom-api-policy-test",
            )
        with pytest.raises(ValueError, match="Unknown integration id"):
            await service.delete_integration(
                actor_principal_kind="human",
                tenant_id="custom-api-policy-test",
                integration_id=integration_id,
                user_id="auth0|custom-api-policy-test",
            )
    finally:
        extension_contribution_registry.restore(policy_snapshot)
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE name LIKE :prefix"), {"prefix": f"api_{slug}_%"})
            await session.execute(
                text("DELETE FROM tools WHERE name LIKE :prefix"),
                {"prefix": f"api_{rejected_slug}_%"},
            )
            if integration_id is not None:
                await session.execute(
                    text("DELETE FROM custom_api_integrations WHERE id = :integration_id"),
                    {"integration_id": UUID(integration_id)},
                )
            await session.commit()
        await database.close()


@pytest.mark.parametrize(
    "auth_type,header,query",
    [("api_key", "X-Key", None), ("bearer", None, None), ("api_key_query", None, "access_key")],
)
async def test_custom_api_auth_and_probe_metadata_round_trip(monkeypatch, auth_type, header, query):
    from agentflow_core.connections import workspace_keys
    from agentflow_core.connections.key_provider import get_key_provider
    from agentflow_core.database.connection import tenant_context

    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def local_database():
        return database

    monkeypatch.setattr(custom_api_catalog, "get_database", local_database)
    monkeypatch.setattr(custom_api_service, "get_database", local_database)
    monkeypatch.setattr(workspace_keys, "get_database", local_database)
    monkeypatch.setenv("ENCRYPTION_KEY", "ab" * 32)
    get_key_provider.cache_clear()
    service = custom_api_service.CustomApiIntegrationService()
    slug = "auth_" + uuid4().hex
    integration_id = None
    try:
        created = await service.create_integration(
            actor_principal_kind="human",
            tenant_id="probe-test",
            slug=slug,
            display_name="Probe API",
            description="Probe API",
            base_url="https://api.example.com",
            auth_type=auth_type,
            auth_header_name=header,
            auth_query_param=query,
            api_key="dummy-encrypted-key",
            test_method="HEAD",
            test_path="/me",
            operations=[],
            agent_ids=[],
            user_id="test-user",
        )
        integration_id = created.id
        provider_id = f"custom_api:{created.id}"
        assert created.configured
        assert created.last_four == "-key"
        assert created.test_path == "/me" and created.test_method == "HEAD"
        assert created.auth_query_param == query
        definition = await service.get_runtime_definition("probe-test", slug)
        assert definition is not None and definition.id == created.id
        assert definition.auth_header_name == ("Authorization" if auth_type == "bearer" else header)
        # Production resolves keys inside a request or job that has bound the tenant.
        async with tenant_context("probe-test"):
            key = await workspace_keys.resolve_tenant_workspace_api_key("probe-test", provider_id=provider_id)
        assert key.value("api_key") == "dummy-encrypted-key"
        async with tenant_context("probe-test"), database.async_session_factory() as session:
            assert await workspace_keys.record_stored_key_check(session, provider_id=provider_id, error=None)
            await session.commit()
        probed = await service.get_integration("probe-test", created.id)
        assert probed is not None
        assert (probed.status, probed.last_test_error) == ("connected", None)
        assert probed.last_tested_at is not None
        async with database.async_session_factory() as session:
            ciphertext = (
                await session.execute(
                    text(
                        "SELECT secret_ciphertext FROM connections WHERE owner_kind = 'workspace' AND provider_id = :id"
                    ),
                    {"id": provider_id},
                )
            ).scalar_one()
            assert "dummy-encrypted-key" not in ciphertext
        assert await service.delete_integration(
            actor_principal_kind="human", tenant_id="probe-test", integration_id=created.id, user_id="test-user"
        )
        integration_id = None
        async with database.async_session_factory() as session:
            remaining = await session.execute(
                text("SELECT count(*) FROM connections WHERE provider_id = :id"), {"id": provider_id}
            )
            assert remaining.scalar_one() == 0
    finally:
        if integration_id:
            await service.delete_integration(
                actor_principal_kind="human", tenant_id="probe-test", integration_id=integration_id, user_id="test-user"
            )
        await database.close()
        get_key_provider.cache_clear()


async def test_tool_save_rejects_missing_and_unconfigured_integration_references(monkeypatch):
    """A bad reference cannot create a tool or replace a previously valid one."""

    from agentflow_core.app.endpoints import tools as tool_routes
    from agentflow_core.integrations import custom_api_references
    from agentflow_core.tools import tool_service
    from tests.fixtures.principals import authenticated_principal_fixture

    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def local_database():
        return database

    monkeypatch.setattr(custom_api_catalog, "get_database", local_database)
    monkeypatch.setattr(custom_api_service, "get_database", local_database)
    monkeypatch.setattr(custom_api_references, "get_database", local_database)
    monkeypatch.setattr(tool_service, "get_database", local_database)
    suffix = uuid4().hex
    slug = "reference_" + suffix
    name = "reference_tool_" + suffix
    service = custom_api_service.CustomApiIntegrationService()
    created = await service.create_integration(
        actor_principal_kind="human",
        tenant_id="reference-test",
        slug=slug,
        display_name="Reference test",
        description="Test",
        base_url="https://api.example.com",
        auth_type="none",
        auth_header_name=None,
        api_key=None,
        operations=[],
        agent_ids=[],
        user_id="test-user",
    )
    try:
        kwargs = {
            "user_id": "test-user",
            "name": name,
            "description": "Test reference",
            "function_code": f"export function {name}() {{ return {{ok:true}}; }}",
            "export_name": name,
        }

        async def preview(reference):
            return await tool_routes.validate_tool_draft(
                {
                    **{key: value for key, value in kwargs.items() if key != "user_id"},
                    "args_schema": {"type": "object", "properties": {}},
                    "integration_dependencies": [{"integration_id": reference, "mode": "required"}],
                },
                current_user=authenticated_principal_fixture(user_id="test-user", tenant_name="reference-test"),
            )

        missing_preview = await preview("missing_" + suffix)
        assert not missing_preview.valid and missing_preview.errors[0].field == "integration_dependencies"
        assert (await preview(slug)).valid
        with pytest.raises(ValueError, match="does not exist in this tenant"):
            await tool_service.ToolService.create_tool(
                **kwargs,
                is_public=True,
                integration_dependencies=[{"integration_id": "missing_" + suffix, "mode": "required"}],
            )
        assert await tool_service.ToolService.get_tool_by_name(name) is None
        tool = await tool_service.ToolService.create_tool(
            **kwargs, is_public=True, integration_dependencies=[{"integration_id": slug, "mode": "required"}]
        )
        with pytest.raises(ValueError, match="does not exist in this tenant"):
            await tool_service.ToolService.update_tool(
                tool.id,
                configuration_patch={
                    "integration_dependencies": [{"integration_id": "missing_" + suffix, "mode": "required"}]
                },
            )
        unchanged = await tool_service.ToolService.get_tool(tool.id)
        assert unchanged.configuration["integration_dependencies"] == [{"integration_id": slug, "mode": "required"}]
        async with database.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE custom_api_integrations SET auth_type='bearer', "
                    "auth_header_name='Authorization' WHERE id=:id"
                ),
                {"id": UUID(created.id)},
            )
            await session.commit()
        unconfigured_preview = await preview(slug)
        assert not unconfigured_preview.valid and "not configured" in unconfigured_preview.errors[0].message
        with pytest.raises(ValueError, match="not configured"):
            await tool_service.ToolService.update_tool(tool.id, description="Changed")
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE name=:name"), {"name": name})
            await session.execute(text("DELETE FROM custom_api_integrations WHERE id=:id"), {"id": UUID(created.id)})
            await session.commit()
        await database.close()


async def test_custom_api_parameters_reach_agent_schema_blocking_is_refused_and_bindings_survive_replace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    slug = f"params_{suffix}"
    integration_id: str | None = None

    async def fake_get_database() -> PostgreSQLSessionPool:
        return database

    monkeypatch.setattr(custom_api_catalog, "get_database", fake_get_database)
    monkeypatch.setattr(custom_api_service, "get_database", fake_get_database)
    service = custom_api_service.CustomApiIntegrationService()

    async def create(operation: dict) -> custom_api_service.CustomApiIntegrationRecord:
        return await service.create_integration(
            actor_principal_kind="human",
            tenant_id="custom-api-params-test",
            slug=slug,
            display_name="Params API",
            description="Parameter name probe.",
            base_url="https://api.example.com/v1",
            auth_type="none",
            auth_header_name=None,
            api_key=None,
            operations=[operation],
            agent_ids=[],
            user_id="auth0|custom-api-params-test",
        )

    async def tool_rows() -> list:
        async with database.async_session_factory() as session:
            return (
                await session.execute(text("SELECT * FROM tools WHERE name LIKE :prefix"), {"prefix": f"api_{slug}_%"})
            ).all()

    try:
        with pytest.raises(
            ValueError, match=re.escape(f"Tool 'api_{slug}_list_orders' parameter 'blocking' is reserved")
        ):
            await create(
                {
                    "key": "list_orders",
                    "description": "List orders.",
                    "method": "GET",
                    "path": "/orders",
                    "parameters": [
                        {"name": "blocking", "location": "query", "required": False, "schema": {"type": "boolean"}}
                    ],
                }
            )
        assert await tool_rows() == []

        created = await create(
            {
                "key": "list_user_orders",
                "description": "List one user's orders.",
                "method": "GET",
                "path": "/users/{user_id}/orders",
                "parameters": [
                    {"name": "user_id", "location": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "verbose", "location": "query", "required": False, "schema": {"type": "boolean"}},
                ],
            }
        )
        integration_id = created.id
        (row,) = await tool_rows()
        runtime = tool_runtime_from_data(ToolService._row_to_tool_data(row))

        properties = runtime.input_schema_openai["properties"]
        assert set(properties) == {"user_id", "verbose"}
        assert properties["user_id"]["type"] == "string"
        assert properties["verbose"]["type"] == "boolean"
        assert runtime.input_schema_openai["required"] == ["user_id"]

        async with database.async_session_factory() as session:
            assert await ToolService.set_tool_argument_settings(
                str(row.id),
                locked_arguments={},
                bound_arguments={"user_id": "current_user_id"},
                session=session,
            )
            await session.commit()
        with pytest.raises(ValueError, match="argument 'user_id'"):
            await service.replace_operations(
                actor_principal_kind="human",
                tenant_id="custom-api-params-test",
                integration_id=integration_id,
                expected_revision=created.revision,
                operations=[
                    {
                        "key": "list_user_orders",
                        "description": "List the caller's orders.",
                        "method": "GET",
                        "path": "/orders",
                        "parameters": [],
                    }
                ],
                agent_ids=[],
                user_id="auth0|custom-api-params-test",
            )
        (kept,) = await tool_rows()
        assert kept.configuration["custom_api"]["path"] == "/users/{user_id}/orders"
        assert kept.configuration["bound_arguments"] == {"user_id": "current_user_id"}
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE name LIKE :prefix"), {"prefix": f"api_{slug}_%"})
            if integration_id is not None:
                await session.execute(
                    text("DELETE FROM custom_api_integrations WHERE id = :integration_id"),
                    {"integration_id": UUID(integration_id)},
                )
            await session.commit()
        await database.close()
