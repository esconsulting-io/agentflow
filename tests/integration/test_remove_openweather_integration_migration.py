"""Revision 0373 lets a tenant's stored tools and credentials that name OpenWeather keep loading, over a real tenant."""

from __future__ import annotations

import importlib
import json
import os
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.integrations.availability import filter_required_integration_tools
from framework.services.tool_service import ToolService, tool_runtime_from_data
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_OWNER = canonical_test_user_id("openweather-removal")
_FUNCTION_CODE = "export async function run(args) {\n  return { ok: true };\n}\n"
_YOUTUBE_PROVIDER_DEPENDENCY = {
    "provider_id": "youtube",
    "required": True,
    "visibility": "catalog",
    "capability": "video_search",
}
# Dependency entries exactly as the previous release persisted them.
_PROVIDER_FORM_DEPENDENCIES = [
    {"provider_id": "openweather", "required": True, "visibility": "catalog", "capability": "current_weather"},
    _YOUTUBE_PROVIDER_DEPENDENCY,
    {"provider_id": None, "required": False, "visibility": "runtime", "capability": "weather_forecast"},
]
_TOOLKIT_FORM_DEPENDENCIES = [
    {"integration_id": "openweather", "mode": "required"},
    {"integration_id": "youtube", "mode": "optional"},
]


async def _create_tool(dependencies: list[dict[str, object]]) -> str:
    tool = await ToolService.create_tool(
        user_id=_OWNER,
        name=f"openweather_removal_{uuid.uuid4().hex[:12]}",
        description="Stored tool naming OpenWeather.",
        function_code=_FUNCTION_CODE,
        integration_dependencies=dependencies,
        export_name="run",
        param_names=[],
    )
    return tool.id


@pytest.mark.asyncio
async def test_stored_openweather_dependencies_and_credentials_are_removed_and_everything_else_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stored tool naming OpenWeather still cannot load after the upgrade, when the upgrade drops a
    dependency on another integration, or when an OpenWeather credential survives or another one is deleted."""
    migration = importlib.import_module("migrations.versions.0373_remove_openweather_integration")
    drop_migration = importlib.import_module("migrations.versions.0437_drop_tenant_integrations")
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    async with disposable_guardrail_tenant("remove-openweather") as (tenant, db):
        engine = sa.create_engine(db.config.connection_string.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                monkeypatch.setattr(drop_migration, "op", Operations(MigrationContext.configure(connection)))
                drop_migration.downgrade()
        finally:
            engine.dispose()
        provider_tool_id = await _create_tool([_YOUTUBE_PROVIDER_DEPENDENCY])
        toolkit_tool_id = await _create_tool([{"integration_id": "youtube", "mode": "optional"}])
        async with db.async_session_factory() as session:
            for tool_id, dependencies in (
                (provider_tool_id, _PROVIDER_FORM_DEPENDENCIES),
                (toolkit_tool_id, _TOOLKIT_FORM_DEPENDENCIES),
            ):
                await session.execute(
                    sa.text(
                        "UPDATE tools SET configuration = jsonb_set(configuration, '{integration_dependencies}', "
                        "CAST(:dependencies AS jsonb)) WHERE id = :id"
                    ),
                    {"id": tool_id, "dependencies": json.dumps(dependencies)},
                )
            for integration_id, deleted in (("openweather", True), ("openweather", False), ("youtube", False)):
                await session.execute(
                    sa.text(
                        """
                        INSERT INTO tenant_integrations (
                            integration_id, encrypted_credentials, credentials_metadata, status,
                            is_active, created_by_user_id, updated_by_user_id, deleted_at
                        ) VALUES (
                            :integration_id, '{"api_key": "ciphertext"}'::jsonb,
                            '{"api_key": {"last_four": "text"}}'::jsonb, 'configured',
                            NOT CAST(:deleted AS boolean), :owner, :owner,
                            CASE WHEN CAST(:deleted AS boolean) THEN NOW() END
                        )
                        """
                    ),
                    {"integration_id": integration_id, "deleted": deleted, "owner": _OWNER},
                )
            await session.commit()

        with pytest.raises(ValueError, match="No integration declares capability 'weather_forecast'"):
            tool_runtime_from_data(await ToolService.get_tool(provider_tool_id))
        # Without a manifest, ``openweather`` reads as a custom API reference this tenant does not define, so the
        # required dependency can never resolve and the tool is withheld from every agent.
        stale_toolkit_tool = tool_runtime_from_data(await ToolService.get_tool(toolkit_tool_id))
        assert await filter_required_integration_tools([stale_toolkit_tool], tenant_id=tenant) == []

        engine = sa.create_engine(db.config.connection_string.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
                migration.upgrade()
                migration.upgrade()
        finally:
            engine.dispose()

        provider_tool = tool_runtime_from_data(await ToolService.get_tool(provider_tool_id))
        assert [dependency.to_dict() for dependency in provider_tool.integration_dependencies] == [
            _YOUTUBE_PROVIDER_DEPENDENCY
        ]
        toolkit_row = await ToolService.get_tool(toolkit_tool_id)
        assert toolkit_row.configuration["integration_dependencies"] == [
            {"integration_id": "youtube", "mode": "optional"}
        ]
        toolkit_tool = tool_runtime_from_data(toolkit_row)
        assert await filter_required_integration_tools([toolkit_tool], tenant_id=tenant) == [toolkit_tool]

        async with db.async_session_factory() as session:
            integrations = await session.execute(
                sa.text("SELECT integration_id FROM tenant_integrations ORDER BY integration_id")
            )
            assert list(integrations.scalars()) == ["youtube"]
