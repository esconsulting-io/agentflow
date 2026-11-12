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

from app.endpoints.knowledge_bases import helpers as kb_helpers, list_get as kb_catalog
from framework.database._catalog_mixin import _ContentCatalogMixin
from framework.database.connection import parse_database_url
from framework.database.tenant_provisioning import TenantProvisioner
from framework.knowledge import system_kbs as system_kbs_module
from framework.knowledge.exceptions import KnowledgeBaseQuarantinedError
from framework.knowledge.system_kbs import SystemKBSpec, sync_system_kb_catalog
from framework.services import knowledge_base_scope_service
from scripts.kb_owner_inventory import (
    ManifestApplyError,
    _canonical_manifest,
    apply_manifest,
    inventory_tenant,
    validate_manifest_coverage,
)
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]

_PRE_OWNER_REVISION = "0227_funder_recovery_role"
_OWNER_REVISION = "0224_scoped_knowledge_base_ownership"
_PRE_SCOPE_LOCAL_NAMES_REVISION = "0244_maintenance_claim_scope_partition"
_SCOPE_LOCAL_NAMES_REVISION = "0245_scope_local_knowledge_base_names"
_PRE_UPLOAD_CUSTODY_REVISION = "0247_merge_kb_topic_heads"
_UPLOAD_CUSTODY_REVISION = "0248_kb_upload_custody_lease"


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


def _insert_legacy_rows(connection: sa.Connection) -> tuple[str, str]:
    knowledge_base_id = str(uuid4())
    operation_id = str(uuid4())
    connection.execute(
        sa.text(
            """
            INSERT INTO knowledge_bases (id, name, config)
            VALUES (CAST(:id AS uuid), :name, '{}'::jsonb)
            """
        ),
        {"id": knowledge_base_id, "name": f"legacy-{knowledge_base_id}"},
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO kb_creation_operations (
                id, tenant_id, target_kb_id, name, normalized_name, source_type,
                created_by_user_id, idempotency_key, request_fingerprint, status
            ) VALUES (
                CAST(:id AS uuid), 'tenant-a', CAST(:target_kb_id AS uuid), :name,
                :name, 'file', 'user-a', :idempotency_key, :fingerprint, 'ready'
            )
            """
        ),
        {
            "id": operation_id,
            "target_kb_id": str(uuid4()),
            "name": f"operation-{operation_id}",
            "idempotency_key": f"key-{operation_id}",
            "fingerprint": "a" * 64,
        },
    )
    return knowledge_base_id, operation_id


@pytest.mark.asyncio
async def test_owner_upgrade_preserves_unknowns_rejects_partial_tuples_and_locks_classification() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", _PRE_OWNER_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            knowledge_base_id, operation_id = _insert_legacy_rows(connection)

        await _alembic(database_url, "upgrade", _OWNER_REVISION)

        with engine.connect() as connection:
            assert connection.execute(
                sa.text(
                    """
                    SELECT owner_provider, owner_scope_type, owner_scope_id
                    FROM knowledge_bases WHERE id = CAST(:id AS uuid)
                    """
                ),
                {"id": knowledge_base_id},
            ).one() == (None, None, None)
            assert connection.execute(
                sa.text(
                    """
                    SELECT owner_protocol_version, owner_provider, owner_scope_type, owner_scope_id
                    FROM kb_creation_operations WHERE id = CAST(:id AS uuid)
                    """
                ),
                {"id": operation_id},
            ).one() == (None, None, None, None)

        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE knowledge_bases SET owner_provider = 'fabrikam' WHERE id = CAST(:id AS uuid)"),
                {"id": knowledge_base_id},
            )

        owner = {"provider": "fabrikam", "scope_type": "account", "scope_id": "downtown"}
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    UPDATE knowledge_bases
                    SET owner_provider = :provider,
                        owner_scope_type = :scope_type,
                        owner_scope_id = :scope_id
                    WHERE id = CAST(:id AS uuid)
                    """
                ),
                {"id": knowledge_base_id, **owner},
            )

        with pytest.raises(sa.exc.DBAPIError), engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    UPDATE kb_creation_operations
                    SET owner_protocol_version = 1,
                        owner_provider = :provider,
                        owner_scope_type = :scope_type,
                        owner_scope_id = :scope_id
                    WHERE id = CAST(:id AS uuid)
                    """
                ),
                {"id": operation_id, **owner},
            )

        owned_operation_id = str(uuid4())
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO kb_creation_operations (
                        id, tenant_id, target_kb_id, name, normalized_name, source_type,
                        created_by_user_id, idempotency_key, request_fingerprint, status,
                        owner_protocol_version, owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES (
                        CAST(:id AS uuid), 'tenant-a', CAST(:target_kb_id AS uuid), :name,
                        :name, 'file', 'user-a', :idempotency_key, :fingerprint, 'ready',
                        1, :provider, :scope_type, :scope_id
                    )
                    """
                ),
                {
                    "id": owned_operation_id,
                    "target_kb_id": str(uuid4()),
                    "name": f"owned-operation-{owned_operation_id}",
                    "idempotency_key": f"owned-key-{owned_operation_id}",
                    "fingerprint": "b" * 64,
                    **owner,
                },
            )

        for table, row_id in (
            ("knowledge_bases", knowledge_base_id),
            ("kb_creation_operations", owned_operation_id),
        ):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                connection.execute(
                    sa.text(
                        f"UPDATE {table} SET owner_scope_id = 'airport' WHERE id = CAST(:id AS uuid)"  # noqa: S608
                    ),
                    {"id": row_id},
                )

        for table, row_id, assignments in (
            (
                "knowledge_bases",
                knowledge_base_id,
                "owner_provider = NULL, owner_scope_type = NULL, owner_scope_id = NULL",
            ),
            (
                "kb_creation_operations",
                owned_operation_id,
                "owner_protocol_version = NULL, owner_provider = NULL, owner_scope_type = NULL, owner_scope_id = NULL",
            ),
        ):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                connection.execute(
                    sa.text(f"UPDATE {table} SET {assignments} WHERE id = CAST(:id AS uuid)"),  # noqa: S608
                    {"id": row_id},
                )

        refusal = await _alembic(
            database_url,
            "downgrade",
            _PRE_OWNER_REVISION,
            expected_returncode=1,
        )
        assert "refusing to discard classified knowledge-base ownership" in refusal
        await _alembic(
            database_url,
            "downgrade",
            _PRE_OWNER_REVISION,
            env_overrides={"ALLOW_DESTRUCTIVE_KB_OWNER_DOWNGRADE": "1"},
        )
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT count(*) FROM knowledge_bases WHERE id = CAST(:id AS uuid)"),
                    {"id": knowledge_base_id},
                )
                == 1
            )
            assert (
                connection.scalar(
                    sa.text("SELECT count(*) FROM kb_creation_operations WHERE id = CAST(:id AS uuid)"),
                    {"id": operation_id},
                )
                == 1
            )
        engine.dispose()


@pytest.mark.asyncio
async def test_reviewed_manifest_assigns_or_quarantines_every_unknown_without_inference() -> None:
    import psycopg
    from psycopg.rows import dict_row

    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", _OWNER_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        assigned_id = str(uuid4())
        quarantined_id = str(uuid4())
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_bases (id, name, config, extra_metadata)
                    VALUES
                        (CAST(:assigned_id AS uuid), :assigned_name, '{}'::jsonb,
                         '{"managed_by":"system_kb"}'::jsonb),
                        (CAST(:quarantined_id AS uuid), :quarantined_name, '{}'::jsonb, '{}'::jsonb)
                    """
                ),
                {
                    "assigned_id": assigned_id,
                    "assigned_name": f"system-{assigned_id}",
                    "quarantined_id": quarantined_id,
                    "quarantined_name": f"ambiguous-{quarantined_id}",
                },
            )

        def connector(_tenant: str, _env: object, read_only: bool):
            options = "-c default_transaction_read_only=on" if read_only else None
            return psycopg.connect(
                database_url.replace("postgresql+psycopg://", "postgresql://"),
                options=options,
                row_factory=dict_row,
            )

        with connector("demo_bms", {}, True) as connection:
            before = inventory_tenant(
                connection,
                "demo_bms",
                declared_system_kb_ids=frozenset({assigned_id}),
            )
        rows = {row["kb_id"]: row for row in before["knowledge_bases"]}
        assert rows[assigned_id]["classification"] == "unknown"
        assert rows[assigned_id]["evidence"]["system_managed"] is True
        assert rows[assigned_id]["evidence"]["binding_scopes"] == []
        assert rows[quarantined_id]["classification"] == "unknown"

        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    UPDATE knowledge_bases
                    SET available = false,
                        extra_metadata = '{"ownership_quarantine":{"manifest_digest":"forged"}}'::jsonb
                    WHERE id = CAST(:id AS uuid)
                    """
                ),
                {"id": quarantined_id},
            )
        with connector("demo_bms", {}, True) as connection:
            forged = inventory_tenant(connection, "demo_bms", declared_system_kb_ids=frozenset({assigned_id}))
        assert (
            next(row for row in forged["knowledge_bases"] if row["kb_id"] == quarantined_id)["classification"]
            == "unknown"
        )

        manifest, digest = _canonical_manifest(
            {
                "version": 1,
                "reviewed_by": "security@example.test",
                "change_id": "SEC-123",
                "classifications": [
                    {
                        "tenant": "demo_bms",
                        "kb_id": assigned_id,
                        "action": "assign",
                        "owner": {
                            "provider": "fabrikam",
                            "scope_type": "product",
                            "scope_id": "demo-bms",
                        },
                        "evidence": "Reviewed code declaration and deployment record",
                        "expected_updated_at": rows[assigned_id]["updated_at"],
                    },
                    {
                        "tenant": "demo_bms",
                        "kb_id": quarantined_id,
                        "action": "quarantine",
                        "reason": "No trustworthy owner evidence",
                        "evidence": "No creation or binding record",
                        "expected_updated_at": rows[quarantined_id]["updated_at"],
                    },
                ],
            }
        )
        validate_manifest_coverage(manifest, [before], digest)
        system_ids = {"demo_bms": frozenset({assigned_id})}
        assert apply_manifest(
            manifest,
            digest,
            env={},
            connector=connector,
            batch_size=1,
            declared_system_kb_ids_by_tenant=system_ids,
        ) == [{"tenant": "demo_bms", "applied": 2, "already_applied": 0}]
        assert apply_manifest(
            manifest,
            digest,
            env={},
            connector=connector,
            batch_size=10,
            declared_system_kb_ids_by_tenant=system_ids,
        ) == [{"tenant": "demo_bms", "applied": 0, "already_applied": 2}]

        with connector("demo_bms", {}, True) as connection:
            after = inventory_tenant(connection, "demo_bms")
        validate_manifest_coverage(manifest, [after], digest)
        rows = {row["kb_id"]: row for row in after["knowledge_bases"]}
        assert rows[assigned_id]["classification"] == "owned"
        assert rows[quarantined_id]["classification"] == "quarantined"
        assert rows[quarantined_id]["available"] is False
        assert after["unclassified_kb_ids"] == []
        assert after["ok_for_strict_read"] is True

        # Historical ownership migration checks above precede current catalog behavior.
        await _alembic(database_url, "upgrade", "head")
        async_engine = create_async_engine(database_url.replace("+psycopg", "+asyncpg"), poolclass=sa.pool.NullPool)

        class AsyncDatabase(_ContentCatalogMixin):
            async_session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

        async_database = AsyncDatabase()
        await sync_system_kb_catalog(
            async_database,
            specs=[
                SystemKBSpec(
                    id=assigned_id,
                    name=f"system-{assigned_id}",
                    description="Owned system KB",
                    agents=(),
                ),
                SystemKBSpec(
                    id=quarantined_id,
                    name=f"ambiguous-{quarantined_id}",
                    description="Quarantined system KB",
                    agents=(),
                ),
            ],
        )
        with pytest.raises(KnowledgeBaseQuarantinedError):
            await async_database.set_db_knowledge_base_available(quarantined_id, True)
        await async_engine.dispose()

        with pytest.raises(sa.exc.DBAPIError), engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE knowledge_bases SET available = true WHERE id = CAST(:id AS uuid)"),
                {"id": quarantined_id},
            )
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    UPDATE knowledge_bases
                    SET owner_quarantine_receipt = NULL
                    WHERE id = CAST(:id AS uuid)
                    """
                ),
                {"id": quarantined_id},
            )

        first_batch_id = "10000000-0000-4000-8000-000000000010"
        stale_batch_id = "10000000-0000-4000-8000-000000000011"
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_bases (id, name, config, available, is_active)
                    VALUES
                        (CAST(:first_id AS uuid), :first_name, '{}'::jsonb, true, true),
                        (CAST(:stale_id AS uuid), :stale_name, '{}'::jsonb, false, false)
                    """
                ),
                {
                    "first_id": first_batch_id,
                    "first_name": f"first-batch-{first_batch_id}",
                    "stale_id": stale_batch_id,
                    "stale_name": f"stale-batch-{stale_batch_id}",
                },
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO scoped_resource_bindings (
                        provider, scope_type, scope_id, resource_type, resource_id
                    ) VALUES ('fabrikam', 'account', 'downtown', 'knowledge_base', :resource_id)
                    """
                ),
                {"resource_id": first_batch_id},
            )
        with connector("demo_bms", {}, True) as connection:
            partial_before = inventory_tenant(connection, "demo_bms")
        partial_rows = {row["kb_id"]: row for row in partial_before["knowledge_bases"]}
        partial_manifest, partial_digest = _canonical_manifest(
            {
                "version": 1,
                "reviewed_by": "security@example.test",
                "change_id": "SEC-124",
                "classifications": [
                    {
                        "tenant": "demo_bms",
                        "kb_id": first_batch_id,
                        "action": "assign",
                        "owner": {
                            "provider": "fabrikam",
                            "scope_type": "account",
                            "scope_id": "downtown",
                        },
                        "evidence": "Reviewed account creation record",
                        "expected_updated_at": partial_rows[first_batch_id]["updated_at"],
                    },
                    {
                        "tenant": "demo_bms",
                        "kb_id": stale_batch_id,
                        "action": "quarantine",
                        "reason": "No trustworthy owner evidence",
                        "evidence": "No creation record",
                        "expected_updated_at": "2000-01-01T00:00:00+00:00",
                    },
                ],
            }
        )
        with pytest.raises(ManifestApplyError) as failure:
            apply_manifest(partial_manifest, partial_digest, env={}, connector=connector, batch_size=1)
        assert failure.value.results == [{"tenant": "demo_bms", "applied": 1, "already_applied": 0}]
        with connector("demo_bms", {}, True) as connection:
            partial_after = inventory_tenant(connection, "demo_bms")
        partial_rows = {row["kb_id"]: row for row in partial_after["knowledge_bases"]}
        assert partial_rows[first_batch_id]["classification"] == "owned"
        assert partial_rows[stale_batch_id]["classification"] == "unknown"
        engine.dispose()


@pytest.mark.asyncio
async def test_owner_upgrade_retries_after_pre_index_ddl_committed() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", _OWNER_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    UPDATE pg_index
                    SET indisvalid = false, indisready = false
                    WHERE indexrelid = 'idx_knowledge_bases_owner_scope'::regclass
                    """
                )
            )
            connection.execute(sa.text("DROP INDEX idx_kb_creation_operations_owner_scope_feed"))
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _PRE_OWNER_REVISION},
            )

        await _alembic(database_url, "upgrade", _OWNER_REVISION)

        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _OWNER_REVISION
            indexes = connection.execute(
                sa.text(
                    """
                    SELECT index_relation.relname, metadata.indisvalid, metadata.indisready
                    FROM pg_index AS metadata
                    JOIN pg_class AS index_relation ON index_relation.oid = metadata.indexrelid
                    WHERE index_relation.relname IN (
                        'idx_knowledge_bases_owner_scope',
                        'idx_kb_creation_operations_owner_scope_feed'
                    )
                    ORDER BY index_relation.relname
                    """
                )
            ).all()
            assert indexes == [
                ("idx_kb_creation_operations_owner_scope_feed", True, True),
                ("idx_knowledge_bases_owner_scope", True, True),
            ]
        engine.dispose()


@pytest.mark.asyncio
async def test_owner_downgrade_refuses_quarantine_only_and_creation_intent_only() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", _OWNER_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        quarantined_id = str(uuid4())
        receipt = {
            "manifest_digest": "a" * 64,
            "reviewed_by": "security@example.test",
            "change_id": "SEC-125",
            "evidence": "Reviewed inventory",
            "reason": "No trustworthy owner evidence",
        }
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_bases (id, name, config, available, owner_quarantine_receipt)
                    VALUES (
                        CAST(:id AS uuid), :name, '{}'::jsonb, false,
                        CAST(:receipt AS jsonb)
                    )
                    """
                ),
                {"id": quarantined_id, "name": f"quarantined-{quarantined_id}", "receipt": json.dumps(receipt)},
            )

        refusal = await _alembic(
            database_url,
            "downgrade",
            _PRE_OWNER_REVISION,
            expected_returncode=1,
        )
        assert "refusing to discard classified knowledge-base ownership" in refusal

        operation_id = str(uuid4())
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM knowledge_bases WHERE id = CAST(:id AS uuid)"),
                {"id": quarantined_id},
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO kb_creation_operations (
                        id, tenant_id, target_kb_id, name, normalized_name, source_type,
                        created_by_user_id, idempotency_key, request_fingerprint, status,
                        owner_protocol_version, owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES (
                        CAST(:id AS uuid), 'tenant-a', CAST(:target_kb_id AS uuid), :name,
                        :name, 'file', 'user-a', :idempotency_key, :fingerprint, 'ready',
                        1, 'fabrikam', 'account', 'downtown'
                    )
                    """
                ),
                {
                    "id": operation_id,
                    "target_kb_id": str(uuid4()),
                    "name": f"intent-{operation_id}",
                    "idempotency_key": f"intent-key-{operation_id}",
                    "fingerprint": "c" * 64,
                },
            )

        refusal = await _alembic(
            database_url,
            "downgrade",
            _PRE_OWNER_REVISION,
            expected_returncode=1,
        )
        assert "refusing to discard classified knowledge-base ownership" in refusal
        engine.dispose()


@pytest.mark.asyncio
async def test_scope_local_name_upgrade_allows_siblings_and_downgrade_refuses_duplicates() -> None:
    """Same names are valid across owners, but never within one owner or a lossy downgrade."""

    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", _PRE_SCOPE_LOCAL_NAMES_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        shared_name = f"shared-parking-{uuid4().hex}"

        def insert_kb(connection: sa.Connection, *, scope_id: str | None) -> None:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_bases (
                        id, name, config, owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES (
                        CAST(:id AS uuid), :name, '{}'::jsonb, :provider, :scope_type, :scope_id
                    )
                    """
                ),
                {
                    "id": str(uuid4()),
                    "name": shared_name,
                    "provider": "fabrikam" if scope_id is not None else None,
                    "scope_type": "account" if scope_id is not None else None,
                    "scope_id": scope_id,
                },
            )

        def insert_operation(connection: sa.Connection, *, scope_id: str | None) -> None:
            operation_id = str(uuid4())
            connection.execute(
                sa.text(
                    """
                    INSERT INTO kb_creation_operations (
                        id, tenant_id, target_kb_id, name, normalized_name, source_type,
                        created_by_user_id, idempotency_key, request_fingerprint, status,
                        owner_protocol_version, owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES (
                        CAST(:id AS uuid), 'tenant-a', CAST(:target_kb_id AS uuid), :name,
                        :name, 'file', 'user-a', :idempotency_key, :fingerprint, 'staging',
                        :protocol_version, :provider, :scope_type, :scope_id
                    )
                    """
                ),
                {
                    "id": operation_id,
                    "target_kb_id": str(uuid4()),
                    "name": shared_name,
                    "idempotency_key": f"key-{operation_id}",
                    "fingerprint": uuid4().hex + uuid4().hex,
                    "protocol_version": 1 if scope_id is not None else None,
                    "provider": "fabrikam" if scope_id is not None else None,
                    "scope_type": "account" if scope_id is not None else None,
                    "scope_id": scope_id,
                },
            )

        with engine.begin() as connection:
            insert_kb(connection, scope_id="downtown")
            insert_operation(connection, scope_id="downtown")

        # Model the residue PostgreSQL leaves when a concurrent unique-index
        # build is cancelled or fails. A retry must remove the INVALID index
        # instead of letting IF NOT EXISTS accept it as protection.
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(sa.text("DROP INDEX uq_kb_creation_operations_active_name"))
        with engine.begin() as connection:
            insert_operation(connection, scope_id="downtown")
        with (
            pytest.raises(sa.exc.IntegrityError),
            engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection,
        ):
            connection.execute(
                sa.text(
                    "CREATE UNIQUE INDEX CONCURRENTLY uq_kb_creation_operations_active_scoped_name "
                    "ON kb_creation_operations "
                    "(tenant_id, owner_provider, owner_scope_type, owner_scope_id, normalized_name) "
                    "WHERE owner_provider IS NOT NULL AND dismissed_at IS NULL "
                    "AND status NOT IN ('ready', 'expired')"
                )
            )
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM kb_creation_operations WHERE normalized_name = :name"),
                {"name": shared_name},
            )
            insert_operation(connection, scope_id="downtown")

        await _alembic(database_url, "upgrade", _SCOPE_LOCAL_NAMES_REVISION)

        with engine.begin() as connection:
            insert_kb(connection, scope_id="airport")
            insert_kb(connection, scope_id=None)
            insert_operation(connection, scope_id="airport")
            insert_operation(connection, scope_id=None)

        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            insert_kb(connection, scope_id="downtown")
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            insert_operation(connection, scope_id="downtown")

        refusal = await _alembic(
            database_url,
            "downgrade",
            _PRE_SCOPE_LOCAL_NAMES_REVISION,
            expected_returncode=1,
        )
        assert "cannot restore tenant-global knowledge-base name uniqueness" in refusal

        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "DELETE FROM kb_creation_operations "
                    "WHERE normalized_name = :name AND owner_scope_id IS DISTINCT FROM 'downtown'"
                ),
                {"name": shared_name},
            )
            connection.execute(
                sa.text(
                    "DELETE FROM knowledge_bases WHERE name = :name AND owner_scope_id IS DISTINCT FROM 'downtown'"
                ),
                {"name": shared_name},
            )

        # A failed downgrade attempt can leave the legacy replacement index
        # present but INVALID. The next retry must remove and rebuild it.
        with engine.begin() as connection:
            insert_kb(connection, scope_id="airport")
        with (
            pytest.raises(sa.exc.IntegrityError),
            engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection,
        ):
            connection.execute(
                sa.text("CREATE UNIQUE INDEX CONCURRENTLY uq_knowledge_bases_name_restore ON knowledge_bases (name)")
            )
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM knowledge_bases WHERE name = :name AND owner_scope_id = 'airport'"),
                {"name": shared_name},
            )

        await _alembic(database_url, "downgrade", _PRE_SCOPE_LOCAL_NAMES_REVISION)
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            insert_kb(connection, scope_id="airport")
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            insert_operation(connection, scope_id="airport")

        # Model interruption after the restore index has already been attached
        # as the global constraint but before scoped indexes are removed. A
        # repeated downgrade must recognize that partial completion.
        await _alembic(database_url, "upgrade", _SCOPE_LOCAL_NAMES_REVISION)
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(
                sa.text("CREATE UNIQUE INDEX CONCURRENTLY uq_knowledge_bases_name_restore ON knowledge_bases (name)")
            )
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "ALTER TABLE knowledge_bases ADD CONSTRAINT uq_knowledge_bases_name "
                    "UNIQUE USING INDEX uq_knowledge_bases_name_restore"
                )
            )

        await _alembic(database_url, "downgrade", _PRE_SCOPE_LOCAL_NAMES_REVISION)
        engine.dispose()


@pytest.mark.asyncio
async def test_upload_custody_downgrade_requires_explicit_destructive_override() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", _UPLOAD_CUSTODY_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        operation_id = str(uuid4())
        resource_id = str(uuid4())
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO kb_creation_operations (
                        id, tenant_id, target_kb_id, name, normalized_name, source_type,
                        created_by_user_id, idempotency_key, request_fingerprint, status,
                        owner_protocol_version, owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES (
                        CAST(:id AS uuid), 'tenant-a', CAST(:target_kb_id AS uuid), :name,
                        :name, 'file', 'user-a', :idempotency_key, :fingerprint, 'ready',
                        1, 'fabrikam', 'account', 'downtown'
                    )
                    """
                ),
                {
                    "id": operation_id,
                    "target_kb_id": str(uuid4()),
                    "name": f"custody-operation-{operation_id}",
                    "idempotency_key": f"custody-key-{operation_id}",
                    "fingerprint": "c" * 64,
                },
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO kb_creation_resource_ledger (
                        id, operation_id, resource_type, resource_key, ownership, status,
                        upload_lease_token, upload_lease_expires_at
                    ) VALUES (
                        CAST(:id AS uuid), CAST(:operation_id AS uuid), 'retained_input',
                        'uploads/live.txt', 'input', 'uploading', :token, now() + interval '5 minutes'
                    )
                    """
                ),
                {"id": resource_id, "operation_id": operation_id, "token": "lease-token"},
            )

        refusal = await _alembic(
            database_url,
            "downgrade",
            _PRE_UPLOAD_CUSTODY_REVISION,
            expected_returncode=1,
        )
        assert "refusing to discard active knowledge-base upload custody" in refusal

        await _alembic(
            database_url,
            "downgrade",
            _PRE_UPLOAD_CUSTODY_REVISION,
            env_overrides={"ALLOW_DESTRUCTIVE_KB_UPLOAD_CUSTODY_DOWNGRADE": "1"},
        )
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT status FROM kb_creation_resource_ledger WHERE id = CAST(:id AS uuid)"),
                    {"id": resource_id},
                )
                == "cleanup_pending"
            )
            assert (
                connection.scalar(
                    sa.text(
                        """
                    SELECT count(*)
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'kb_creation_resource_ledger'
                      AND column_name IN ('upload_lease_token', 'upload_lease_expires_at')
                    """
                    )
                )
                == 0
            )
        engine.dispose()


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
        contender: asyncio.Task[dict[str, int]] | None = None
        try:
            contender = asyncio.create_task(sync_system_kb_catalog(database, specs=[spec]))
            await asyncio.wait_for(reached_transaction_tail.wait(), timeout=10)

            monkeypatch.setattr(system_kbs_module, "_SYSTEM_KB_CATALOG_LOCK_TIMEOUT_SECONDS", 0.1)
            skipped = await sync_system_kb_catalog(database, specs=[skipped_spec])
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
async def test_omitted_scope_catalog_and_assignments_exclude_classified_owners_postgres(monkeypatch) -> None:
    """Compatibility may read legacy rows, but cannot recover a sibling by omitting scope."""
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "compatible")
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, "upgrade", "head")
        engine = create_async_engine(database_url.replace("+psycopg", "+asyncpg"))
        legacy_id, scoped_id = str(uuid4()), str(uuid4())
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text("""
                        INSERT INTO knowledge_bases (id, name, config, is_public, available,
                            owner_provider, owner_scope_type, owner_scope_id)
                        VALUES (CAST(:id AS uuid), :name, '{}'::jsonb, true, true,
                            :provider, :scope_type, :scope_id)
                    """),
                    [
                        {"id": legacy_id, "name": "Legacy", "provider": None, "scope_type": None, "scope_id": None},
                        {
                            "id": scoped_id,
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
            monkeypatch.setattr(kb_helpers, "get_database", AsyncMock(return_value=database))
            monkeypatch.setattr(knowledge_base_scope_service, "get_database", AsyncMock(return_value=database))
            principal = authenticated_principal_fixture(
                user_id="reviewer", email="review@example.com", tenant_name="review"
            )
            request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "state": {}})
            catalog = await kb_catalog.list_knowledge_bases(
                request=request,
                current_user=principal,
                include_unavailable=False,
                limit=100,
                offset=0,
                search=None,
            )
            assert [item.id for item in catalog] == [legacy_id]
            assert await kb_helpers.visible_knowledge_base_ids(request, principal, [scoped_id, legacy_id]) == [
                legacy_id
            ]
            assert await kb_helpers.visible_knowledge_base_ids(None, principal, [scoped_id, legacy_id]) == [legacy_id]
            assert await knowledge_base_scope_service.runtime_visible_knowledge_base_scope([scoped_id, legacy_id]) == [
                legacy_id
            ]
        finally:
            await engine.dispose()
