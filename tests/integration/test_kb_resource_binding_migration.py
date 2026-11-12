"""PostgreSQL proof for legacy knowledge-base binding canonicalization."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from framework.database.tenant_provisioning import TenantProvisioner
from scripts.audit_kb_binding_canonicalization import _AUDIT_SQL

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]

_PREVIOUS_REVISION = "0248_kb_upload_custody_lease"
_MIGRATION_REVISION = "0249_canonicalize_kb_resource_bindings"


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


@asynccontextmanager
async def _disposable_migration_database():
    database_name = f"migration-test-kb-bindings-{uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(database_name)
    database_url = sa.engine.make_url(_sync_url()).set(database=database_name).render_as_string(hide_password=False)
    try:
        yield database_url
    finally:
        await provisioner.deprovision_tenant(database_name, force=True, deprovision_s3_bucket=False)


async def _alembic(database_url: str, revision: str, *, expected_returncode: int = 0) -> str:
    root = Path(__file__).parents[2]
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    env["PYTHON_DOTENV_DISABLED"] = "1"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(root / "alembic.ini"),
        "upgrade",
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
async def test_binding_upgrade_canonicalizes_live_aliases_and_removes_orphans() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, _PREVIOUS_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        legacy_id = str(uuid4())
        dedupe_id = str(uuid4())
        exact_id = str(uuid4())
        owned_name_id = str(uuid4())

        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_bases (
                        id, name, config, owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES
                        (CAST(:legacy_id AS uuid), 'Legacy Policy', '{}'::jsonb, 'fabrikam', 'account', 'legacy'),
                        (CAST(:dedupe_id AS uuid), 'Legacy Policy', '{}'::jsonb, 'fabrikam', 'account', 'dedupe'),
                        (CAST(:exact_id AS uuid), 'Canonical Policy', '{}'::jsonb, 'fabrikam', 'account', 'airport'),
                        (CAST(:owned_id AS uuid), 'Owned Named Policy', '{}'::jsonb, 'fabrikam', 'account', 'downtown')
                    """
                ),
                {
                    "legacy_id": legacy_id,
                    "dedupe_id": dedupe_id,
                    "exact_id": exact_id,
                    "owned_id": owned_name_id,
                },
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO scoped_resource_bindings (
                        provider, scope_type, scope_id, resource_type, resource_id
                    ) VALUES
                        ('fabrikam', 'account', 'legacy', 'knowledge-base', 'Legacy Policy'),
                        ('fabrikam', 'account', 'owned-name', 'knowledge-base', 'Owned Named Policy'),
                        ('fabrikam', 'account', 'exact', 'knowledge-base', :exact_id),
                        ('fabrikam', 'account', 'dedupe', 'knowledge-base', 'Legacy Policy'),
                        ('fabrikam', 'account', 'dedupe', 'knowledge_base', :dedupe_id),
                        ('fabrikam', 'account', 'orphan', 'knowledge_base', 'Deleted Policy')
                    """
                ),
                {"exact_id": exact_id, "dedupe_id": dedupe_id},
            )
            audit = connection.execute(sa.text(_AUDIT_SQL)).mappings().one()
            assert audit["orphan_count"] == 2
            assert audit["mergeable_duplicate_count"] == 1
            assert audit["conflicts"] == []

        await _alembic(database_url, _MIGRATION_REVISION)

        with engine.connect() as connection:
            rows = connection.execute(
                sa.text(
                    """
                    SELECT scope_id, resource_type, resource_id
                    FROM scoped_resource_bindings
                    ORDER BY scope_id
                    """
                )
            ).all()
        engine.dispose()

        assert rows == [
            ("dedupe", "knowledge_base", dedupe_id),
            ("exact", "knowledge_base", exact_id),
            ("legacy", "knowledge_base", legacy_id),
        ]


@pytest.mark.asyncio
async def test_binding_upgrade_reports_and_preserves_conflicting_policy_rows() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, _PREVIOUS_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        kb_id = str(uuid4())

        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_bases (
                        id, name, config, owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES (
                        CAST(:kb_id AS uuid), 'Conflicting Policy', '{}'::jsonb,
                        'fabrikam', 'account', 'airport'
                    )
                    """
                ),
                {"kb_id": kb_id},
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO scoped_resource_bindings (
                        provider, scope_type, scope_id, resource_type, resource_id, binding_action
                    ) VALUES
                        ('fabrikam', 'account', 'airport', 'knowledge-base', 'Conflicting Policy', 'remove'),
                        ('fabrikam', 'account', 'airport', 'knowledge_base', :kb_id, 'add')
                    """
                ),
                {"kb_id": kb_id},
            )
            audit = connection.execute(sa.text(_AUDIT_SQL)).mappings().one()
            assert audit["orphan_count"] == 0
            assert audit["mergeable_duplicate_count"] == 0
            assert [conflict["reason"] for conflict in audit["conflicts"]] == ["conflicting_policy"]

        output = await _alembic(database_url, _MIGRATION_REVISION, expected_returncode=1)
        assert "conflict after UUID canonicalization" in output

        with engine.connect() as connection:
            rows = connection.execute(
                sa.text(
                    """
                    SELECT resource_type, resource_id, binding_action
                    FROM scoped_resource_bindings
                    ORDER BY binding_action
                    """
                )
            ).all()
            revision = connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
        engine.dispose()

        assert rows == [
            ("knowledge_base", kb_id, "add"),
            ("knowledge-base", "Conflicting Policy", "remove"),
        ]
        assert revision == _PREVIOUS_REVISION


@pytest.mark.asyncio
async def test_binding_upgrade_blocks_unresolved_cross_scope_denials() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, _PREVIOUS_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        first_id = str(uuid4())
        second_id = str(uuid4())

        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO knowledge_bases (
                        id, name, config, owner_provider, owner_scope_type, owner_scope_id
                    ) VALUES
                        (CAST(:first_id AS uuid), 'Shared Policy', '{}'::jsonb, 'fabrikam', 'account', 'airport'),
                        (CAST(:second_id AS uuid), 'Shared Policy', '{}'::jsonb, 'fabrikam', 'account', 'downtown')
                    """
                ),
                {"first_id": first_id, "second_id": second_id},
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO scoped_resource_bindings (
                        provider, scope_type, scope_id, resource_type, resource_id, binding_action
                    ) VALUES (
                        'fabrikam', 'account', 'hq', 'knowledge-base', 'Shared Policy', 'remove'
                    )
                    """
                )
            )
            audit = connection.execute(sa.text(_AUDIT_SQL)).mappings().one()
            assert audit["orphan_count"] == 1
            assert audit["mergeable_duplicate_count"] == 0
            assert [conflict["reason"] for conflict in audit["conflicts"]] == ["unresolved_deny"]
            assert audit["orphan_bindings"][0]["binding_action"] == "remove"

        output = await _alembic(database_url, _MIGRATION_REVISION, expected_returncode=1)
        assert "unresolved knowledge-base deny binding" in output

        with engine.connect() as connection:
            row_count = connection.scalar(sa.text("SELECT count(*) FROM scoped_resource_bindings"))
            revision = connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
        engine.dispose()

        assert row_count == 1
        assert revision == _PREVIOUS_REVISION
