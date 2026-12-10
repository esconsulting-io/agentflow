"""PostgreSQL proof for additive, immutable KB ownership persistence."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.responses import Response

from app.endpoints.knowledge_bases import authorization as kb_authorization, list_get as kb_catalog
from framework.database import connection as database_connection
from framework.database._catalog_mixin import _ContentCatalogMixin
from framework.database.bounded_transaction import lock_wait
from framework.database.connection import parse_database_url
from framework.database.tenant_provisioning import TenantProvisioner
from framework.knowledge import system_kbs as system_kbs_module
from framework.knowledge.system_kbs import SystemKBSpec, sync_system_kb_catalog
from framework.services import knowledge_base_scope_service
from tests.fixtures.knowledge_bases import stored_config
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


@asynccontextmanager
async def _disposable_migration_database():
    database_name = f"migration-test-kb-owner-{uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(database_name)
    database_url = sa.engine.make_url(_sync_url()).set(database=database_name).render_as_string(hide_password=False)
    try:
        yield database_url
    finally:
        await provisioner.deprovision_tenant(database_name, force=True, deprovision_s3_bucket=False)


async def _alembic(
    database_url: str,
    command: str,
    revision: str,
    *,
    expected_returncode: int = 0,
    env_overrides: dict[str, str] | None = None,
) -> str:
    root = Path(__file__).parents[2]
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    env["PYTHON_DOTENV_DISABLED"] = "1"
    env.update(env_overrides or {})
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(root / "alembic.ini"),
        command,
        revision,
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    output = (stdout + stderr).decode(errors="replace")
    assert process.returncode == expected_returncode, output
    return output


@pytest.mark.asyncio
async def test_system_kb_catalog_sync_serializes_the_entire_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", "head")
        async_engine = create_async_engine(database_url.replace("+psycopg", "+asyncpg"), poolclass=sa.pool.NullPool)
        session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

        class AsyncDatabase(_ContentCatalogMixin):
            async_session_factory = session_factory

        database = AsyncDatabase()
        spec_id = str(uuid4())
        spec = SystemKBSpec(
            id=spec_id,
            name=f"serialized-system-kb-{spec_id}",
            description="Catalog lock proof",
            agents=(),
        )
        skipped_spec_id = str(uuid4())
        skipped_spec = SystemKBSpec(
            id=skipped_spec_id,
            name=f"skipped-system-kb-{skipped_spec_id}",
            description="Catalog contention proof",
            agents=(),
        )
        reached_transaction_tail = asyncio.Event()
        release_transaction = asyncio.Event()

        async def pause_before_commit(_db, *, session) -> None:
            reached_transaction_tail.set()
            await release_transaction.wait()

        monkeypatch.setattr(
            system_kbs_module,
            "sync_agent_tool_requirements",
            pause_before_commit,
        )
        monkeypatch.setattr(
            system_kbs_module,
            "resolve_tenant_model",
            AsyncMock(
                return_value=SimpleNamespace(
                    model="openai/text-embedding-3-small", policy=SimpleNamespace(mode="platform")
                )
            ),
        )
        contender: asyncio.Task[dict[str, int]] | None = None
        try:
            contender = asyncio.create_task(sync_system_kb_catalog(database, specs=[spec], tenant="kb-owner-migration"))
            await asyncio.wait_for(reached_transaction_tail.wait(), timeout=10)

            # The catalog lock wait is shortened from its production bound so a held lock is skipped quickly.
            monkeypatch.setattr(system_kbs_module, "lock_wait", lambda session, _seconds: lock_wait(session, 0.1))
            skipped = await sync_system_kb_catalog(database, specs=[skipped_spec], tenant="kb-owner-migration")
            assert skipped["skipped_locked"] == 1

            async with session_factory() as observer:
                acquired = await observer.scalar(
                    sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                    {"lock_key": "agentflow:system-kb-catalog-sync:v1"},
                )
                skipped_row_count = await observer.scalar(
                    sa.text("SELECT count(*) FROM knowledge_bases WHERE id = CAST(:id AS uuid)"),
                    {"id": skipped_spec_id},
                )
                await observer.rollback()
            assert acquired is False
            assert skipped_row_count == 0

            release_transaction.set()
            await asyncio.wait_for(contender, timeout=10)
            async with session_factory() as verifier:
                row_count = await verifier.scalar(
                    sa.text("SELECT count(*) FROM knowledge_bases WHERE id = CAST(:id AS uuid)"),
                    {"id": spec_id},
                )
            assert row_count == 1
        finally:
            release_transaction.set()
            if contender is not None and not contender.done():
                contender.cancel()
            if contender is not None:
                await asyncio.gather(contender, return_exceptions=True)
            await async_engine.dispose()


@pytest.mark.asyncio
async def test_omitted_scope_catalog_and_assignments_exclude_owned_knowledge_bases_postgres(monkeypatch) -> None:
    """A caller with no selected scope reads tenant-wide KBs and cannot recover an owned one by omitting scope."""
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", "head")
        engine = create_async_engine(database_url.replace("+psycopg", "+asyncpg"))
        legacy_id, scoped_id = str(uuid4()), str(uuid4())
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text("""
                        INSERT INTO knowledge_bases (id, name, config, is_public, available,
                            owner_provider, owner_scope_type, owner_scope_id, published_at)
                        VALUES (CAST(:id AS uuid), :name, CAST(:config AS jsonb), true, true,
                            :provider, :scope_type, :scope_id, now())
                    """),
                    [
                        {
                            "id": legacy_id,
                            "name": "Legacy",
                            "config": json.dumps(stored_config()),
                            "provider": None,
                            "scope_type": None,
                            "scope_id": None,
                        },
                        {
                            "id": scoped_id,
                            "config": json.dumps(stored_config()),
                            "name": "Scoped secret",
                            "provider": "fabrikam",
                            "scope_type": "account",
                            "scope_id": "airport",
                        },
                    ],
                )

            async def agents_by_kb(ids):
                return {kb_id: [] for kb_id in ids}

            database = SimpleNamespace(
                async_session_factory=async_sessionmaker(engine),
                get_agent_refs_by_kb=agents_by_kb,
            )
            monkeypatch.setattr(kb_catalog, "get_database", AsyncMock(return_value=database))
            monkeypatch.setattr(database_connection, "get_database", AsyncMock(return_value=database))
            monkeypatch.setattr(knowledge_base_scope_service, "get_database", AsyncMock(return_value=database))
            principal = authenticated_principal_fixture(
                user_id="reviewer", email="review@example.com", tenant_name="review"
            )
            request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "state": {}})
            catalog = await kb_catalog.list_knowledge_bases(
                request=request,
                response=Response(),
                current_user=principal,
                include_unavailable=False,
                limit=100,
                search=None,
            )
            assert [item.id for item in catalog] == [legacy_id]
            assert await kb_authorization.visible_knowledge_base_ids(request, principal, [scoped_id, legacy_id]) == [
                legacy_id
            ]
            assert await kb_authorization.visible_knowledge_base_ids(None, principal, [scoped_id, legacy_id]) == [
                legacy_id
            ]
            assert await knowledge_base_scope_service.runtime_visible_knowledge_base_scope([scoped_id, legacy_id]) == [
                legacy_id
            ]
        finally:
            await engine.dispose()
