"""Optional deployment evidence preserves populated accounting across rollback."""

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from tests.fixtures.migration_rollback import REVERSIBLE_HEAD
from tests.integration.test_execution_charge_persistence_postgres import (
    _disposable_database,
    _insert_usage,
    _receipt_charge_fields,
    _run_alembic,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def test_populated_upgrade_and_rollback_preserve_history_without_inventing_installation_ids():
    async with _disposable_database() as url:
        status, output = await _run_alembic(url, "upgrade", "0239_merge_first_use_api")
        assert status == 0, output
        engine = sa.create_engine(url)
        try:
            with engine.begin() as conn:
                _insert_usage(conn, key="historical", **_receipt_charge_fields())
                before = conn.execute(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u")).scalar_one()
            status, output = await _run_alembic(url, "upgrade", REVERSIBLE_HEAD)
            assert status == 0, output
            with engine.begin() as conn:
                assert conn.execute(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u")).scalar_one() == before
                fields = {**_receipt_charge_fields(), "installation_id": None}
                _insert_usage(conn, key="tenant-owned", **fields)
                assert (
                    conn.scalar(
                        sa.text("SELECT installation_id FROM llm_usage_events WHERE usage_event_key='tenant-owned'")
                    )
                    is None
                )
                assert conn.scalar(sa.text("SELECT to_regclass('tenant_installation')")) is None
                assert conn.scalar(sa.text("SELECT to_regclass('tenant_provider_billing_scopes')")) is None
            with pytest.raises(IntegrityError), engine.begin() as conn:
                _insert_usage(conn, key="missing-provider-evidence", **{**fields, "credential_version_id": None})
            with engine.connect() as conn:
                saved = (
                    conn.execute(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u ORDER BY usage_event_key"))
                    .scalars()
                    .all()
                )
            # Downgrade must retain compatible evidence, not restore a constraint
            # that would require deleting/relabeling the new historical row.
            status, output = await _run_alembic(url, "downgrade", "0239_merge_first_use_api")
            assert status == 0, output
            with engine.begin() as conn:
                assert (
                    conn.execute(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u ORDER BY usage_event_key"))
                    .scalars()
                    .all()
                    == saved
                )
                _insert_usage(conn, key="old-writer-after-rollback", **_receipt_charge_fields())
                assert conn.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 3
            status, output = await _run_alembic(url, "upgrade", "head")
            assert status == 0, output
        finally:
            engine.dispose()


async def test_tenant_routing_and_background_usage_stay_in_the_selected_database(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from framework.database import connection
    from framework.services import outbox_handlers, outbox_service
    from framework.services.tenant_llm_service import TenantLLMService
    from tests.integration.test_execution_charge_persistence_postgres import _usage_event

    async with _disposable_database() as url_a, _disposable_database() as url_b:
        databases = {}
        engines = []
        for tenant, url in (("tenant-a", url_a), ("tenant-b", url_b)):
            status, output = await _run_alembic(url, "upgrade", "head")
            assert status == 0, output
            engine = create_async_engine(url.replace("+psycopg", "+asyncpg"))
            engines.append(engine)
            databases[tenant] = SimpleNamespace(async_session_factory=async_sessionmaker(engine))

        async def lookup(tenant):
            return databases[tenant]

        monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", lookup)
        try:
            for tenant in databases:
                async with connection.tenant_context(tenant):
                    db = await connection.get_database()
                    assert db is databases[tenant]
                    event = replace(_usage_event(), tenant_name=tenant, installation_id=None)
                    async with db.async_session_factory() as session:
                        await outbox_service.enqueue_outbox_in_session(session, "record_llm_usage", event.to_payload())
                        await session.commit()
                    assert await outbox_service.drain_outbox(limit=1) == 1
                    async with db.async_session_factory() as session:
                        assert (
                            await session.execute(sa.text("SELECT tenant_name, installation_id FROM llm_usage_events"))
                        ).all() == [(tenant, None)]
                        assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0

            async with connection.tenant_context("tenant-a"):
                with pytest.raises(ValueError, match="Provider configuration tenant differs"):
                    async with TenantLLMService()._database_for_tenant("tenant-b"):
                        pytest.fail("Conflicting provider configuration must not access the other database")

            # An explicit payload cannot redirect a worker already scoped to B.
            # A missing worker scope must not use the process's default tenant.
            for context in ("tenant-b", None):
                previous = connection.get_current_tenant()
                connection.set_current_tenant(context)
                try:
                    with pytest.raises(ValueError, match="must match the active worker tenant"):
                        await outbox_handlers._record_llm_usage(_usage_event().to_payload())
                finally:
                    connection.set_current_tenant(previous)
            for db in databases.values():
                async with db.async_session_factory() as session:
                    assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
        finally:
            for engine in engines:
                await engine.dispose()
