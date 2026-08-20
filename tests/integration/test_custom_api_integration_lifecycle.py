"""Database-backed lifecycle contract for tenant-defined API integrations."""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent
from framework.database.postgresql import PostgreSQLDatabase
from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.integrations import custom_api_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def test_custom_api_lifecycle_reconciles_authoritative_agent_assignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    agent_a = f"custom-api-a-{suffix}"
    agent_b = f"custom-api-b-{suffix}"
    slug = f"orders_{suffix}"
    integration_id: str | None = None

    async def fake_get_database() -> PostgreSQLDatabase:
        return database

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
            tenant_id="custom-api-test",
            slug=slug,
            display_name="Orders API",
            description="Read order data.",
            base_url="https://api.example.com/v1",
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
        assert created.revision == 1
        assert created.tool_bindings == ((tool_name, agent_a), (tool_name, agent_b))

        replaced = await service.replace_operations(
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

        async with database.async_session_factory() as session:
            assignments = (
                await session.execute(
                    text(
                        """
                        SELECT at.agent_id, at.is_active
                        FROM agent_tools at JOIN tools t ON t.id = at.tool_id
                        WHERE t.name = :tool_name ORDER BY at.agent_id
                        """
                    ),
                    {"tool_name": tool_name},
                )
            ).all()
        assert [(row.agent_id, row.is_active) for row in assignments] == [(agent_a, False), (agent_b, True)]

        assert await service.delete_integration(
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
                        SELECT t.is_active AS tool_active, bool_or(at.is_active) AS any_assignment_active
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
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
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

    async def fake_get_database() -> PostgreSQLDatabase:
        return database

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
                        SELECT t.is_active AS tool_active, at.is_active AS assignment_active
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
                tenant_id="custom-api-policy-test",
                integration_id=integration_id,
                expected_revision=2,
                operations=[operation("visible"), operation("hidden")],
                agent_ids=[agent_id],
                user_id="auth0|custom-api-policy-test",
            )
        with pytest.raises(ValueError, match="Unknown integration id"):
            await service.delete_integration(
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
