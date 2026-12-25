"""Ownership, migration and atomic shared PATCH contracts on real PostgreSQL."""

import asyncio
import importlib
import os
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentflow_core.content_sources.registry import ExtensionRegistry, LoadedExtension
from agentflow_core.database.connection import get_current_tenant, parse_database_url, tenant_context
from agentflow_core.database.migration_models import UserSettings
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.user_settings_store import UserSettingsStore
from agentflow_core.extensions import AgentFlowExtension
from agentflow_core.models.settings_patch import SettingsPatch
from agentflow_core.settings import reader, settings_service, tenant_config_service, tenant_config_store
from agentflow_core.settings.reader import DEFAULT_SETTINGS
from agentflow_core.settings.settings_service import SettingsService

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.mark.parametrize("shared", [False, True], ids=["user-default", "tenant-opt-in"])
async def test_settings_ownership_atomic_patch_reset_and_isolation(monkeypatch, shared):
    config = parse_database_url(os.environ["DATABASE_URL"])
    engine = create_async_engine(config.connection_string)
    schemas = [f"settings_{uuid4().hex}" for _ in range(2)]
    databases = {}
    engines = []
    first_write = asyncio.Event()
    release_write = asyncio.Event()

    class CoordinatedSession(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            result = await super().execute(statement, *args, **kwargs)
            if shared and str(statement).startswith("UPDATE tenant_config") and not first_write.is_set():
                first_write.set()
                await release_write.wait()
            return result

    migration = importlib.import_module("agentflow_core.migrations.versions.0251_tenant_chat_settings")
    registry = ExtensionRegistry()
    registry.register(
        LoadedExtension(
            "test",
            AgentFlowExtension(id="settings-test", version="1.0.0", register=lambda: None, tenant_chat_settings=shared),
        )
    )
    monkeypatch.setattr(settings_service, "extension_registry", registry)
    monkeypatch.setattr(reader, "extension_registry", registry)
    invalidated = []
    monkeypatch.setattr(settings_service, "invalidate_tenant_prompt_block_cache", invalidated.append)
    monkeypatch.setattr(settings_service, "invalidate_user_prompt_block_cache", lambda **_: None)

    async def get_database():
        return databases[get_current_tenant()]

    monkeypatch.setattr(reader, "get_database", get_database)
    monkeypatch.setattr(tenant_config_store, "get_database", get_database)
    monkeypatch.setattr(tenant_config_service, "get_database", get_database)
    try:
        for schema in schemas:
            async with engine.begin() as connection:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            tenant_engine = create_async_engine(
                config.connection_string,
                connect_args={"server_settings": {"search_path": schema, "application_name": schema}},
            )
            engines.append(tenant_engine)
            async with tenant_engine.begin() as connection:
                await connection.execute(
                    text(
                        "CREATE TABLE tenant_config "
                        "(id uuid PRIMARY KEY, updated_by_user_id text, updated_at timestamptz)"
                    )
                )
                await connection.execute(
                    text("INSERT INTO tenant_config (id) VALUES ('00000000-0000-0000-0000-000000000001')")
                )
                await connection.run_sync(UserSettings.__table__.create)

                def upgrade(sync_connection):
                    with Operations.context(MigrationContext.configure(sync_connection)):
                        migration.upgrade()

                await connection.run_sync(upgrade)
            database = PostgreSQLSessionPool(config)
            database.async_session_factory = async_sessionmaker(
                tenant_engine, class_=CoordinatedSession, expire_on_commit=False
            )
            databases[schema] = database

        service = SettingsService()
        async with tenant_context(schemas[0]):
            # Pre-existing personal data must never become the shared baseline.
            await UserSettingsStore(databases[schemas[0]]).upsert_user_settings(
                "alice",
                {"personalization": {"aboutUser": "Private profile"}},
                validate_merged=service._validate_stored_settings,
            )
            initial = await service.get_settings("alice")
            assert initial["personalization"]["aboutUser"] == ("" if shared else "Private profile")
            assert await service.get_settings("bob") == DEFAULT_SETTINGS
            if shared:
                for operation in (
                    service.update_settings("bob", SettingsPatch.model_validate({"general": {"showReasoning": False}})),
                    service.reset_settings("bob"),
                ):
                    with pytest.raises(PermissionError, match="Tenant admin permission required"):
                        await operation
                assert await service.get_settings("bob") == DEFAULT_SETTINGS

            first = asyncio.create_task(
                service.update_settings(
                    "alice", SettingsPatch.model_validate({"general": {"showReasoning": False}}), is_tenant_admin=True
                )
            )
            if shared:
                await asyncio.wait_for(first_write.wait(), timeout=5)
            second = asyncio.create_task(
                service.update_settings(
                    "alice",
                    SettingsPatch.model_validate({"general": {"streamingEnabled": False}}),
                    is_tenant_admin=True,
                )
            )
            try:
                if shared:
                    # Wait until the second transaction blocks. Without the read
                    # lock it reads stale JSON, blocks on UPDATE, and loses a patch.
                    async with asyncio.timeout(5), engine.connect() as monitor:
                        while not (
                            await monitor.execute(
                                text(
                                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                    "WHERE application_name = :name AND wait_event_type = 'Lock')"
                                ),
                                {"name": schemas[0]},
                            )
                        ).scalar_one():
                            await monitor.commit()
                            await asyncio.sleep(0.01)
            finally:
                release_write.set()
                await asyncio.gather(first, second)
            alice = await service.get_settings("alice")
            bob = await service.get_settings("bob")
            assert alice["general"]["showReasoning"] is False
            assert alice["general"]["streamingEnabled"] is False
            assert bob == (alice if shared else DEFAULT_SETTINGS)
            async with tenant_context(schemas[1]):
                assert await service.get_settings("alice") == DEFAULT_SETTINGS

            capture = service.capture_client_timezone("alice", client_timezone="Europe/Berlin", user_settings=alice)
            assert capture is not None
            await capture
            assert await service.resolve_user_timezone("alice") == "Europe/Berlin"
            assert await service.resolve_user_timezone("bob") is None
            async with tenant_context(schemas[1]):
                assert await service.resolve_user_timezone("alice") is None
            with pytest.raises(ValueError, match="Read-only personalization"):
                SettingsPatch.model_validate({"personalization": {"detectedTimezone": "America/New_York"}})

            reset = await service.reset_settings("alice", is_tenant_admin=True)
            expected = service._complete_settings(
                {"personalization": {"detectedTimezone": "Europe/Berlin"}} if shared else {}
            )
            assert reset == expected
            assert await service.get_settings("bob") == DEFAULT_SETTINGS
            stored = await UserSettingsStore(databases[schemas[0]]).get_user_settings("alice")
            assert stored.settings == (
                {"personalization": {"aboutUser": "Private profile", "detectedTimezone": "Europe/Berlin"}}
                if shared
                else {}
            )
            assert invalidated == ([schemas[0]] * 3 if shared else [])
    finally:
        for tenant_engine in engines:
            await tenant_engine.dispose()
        async with engine.begin() as connection:
            for schema in schemas:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
