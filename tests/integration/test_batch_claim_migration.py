"""PostgreSQL proof for claim-fencing migration classification and item repair."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import importlib
import os
from pathlib import Path
import sys
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from framework.database.tenant_provisioning import TenantProvisioner

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
]


def _script_head() -> str:
    """Head revision of the core migration lineage."""

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    return ScriptDirectory.from_config(config).get_current_head()


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


@asynccontextmanager
async def _disposable_migration_database():
    database_name = f"migration-test-claim-{uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(database_name)
    database_url = sa.engine.make_url(_sync_url()).set(database=database_name).render_as_string(hide_password=False)
    try:
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT current_database()")) == database_name
        engine.dispose()
        yield database_url
    finally:
        await provisioner.deprovision_tenant(database_name, force=True, deprovision_s3_bucket=False)


async def _upgrade(database_url: str, revision: str) -> None:
    returncode, output = await _run_alembic(database_url, "upgrade", revision)
    assert returncode == 0, output


async def _run_alembic(database_url: str, command: str, revision: str) -> tuple[int, str]:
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
        command,
        revision,
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    return process.returncode or 0, (stdout + stderr).decode(errors="replace")


def _create_legacy_batch_tables(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            """
            CREATE TEMP TABLE batch_jobs (
                id varchar(255) PRIMARY KEY,
                created_by_user_id varchar(255),
                status varchar(50) NOT NULL,
                total_items integer NOT NULL DEFAULT 0,
                processed_items integer NOT NULL DEFAULT 0,
                metadata jsonb,
                error text,
                created_at timestamptz NOT NULL DEFAULT now(),
                started_at timestamptz,
                completed_at timestamptz,
                run_after timestamptz
            ) ON COMMIT DROP;

            CREATE TEMP TABLE batch_job_items (
                job_id varchar(255) NOT NULL REFERENCES batch_jobs(id) ON DELETE CASCADE,
                item_index integer NOT NULL,
                item_data jsonb,
                status varchar(50) NOT NULL DEFAULT 'pending',
                result jsonb,
                error text,
                processed_at timestamptz,
                PRIMARY KEY (job_id, item_index)
            ) ON COMMIT DROP
            """
        )
    )


@pytest.mark.asyncio
async def test_real_0168_to_0169_upgrade_classifies_abandoned_headers_and_items() -> None:
    async with _disposable_migration_database() as database_url:
        await _upgrade(database_url, "0168_merge_guardrail_and_scheduled_wakeup_heads")
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO batch_jobs (id, status, total_items, processed_items, metadata, started_at)
                    VALUES
                        (
                            'local', 'processing', 2, 1,
                            '{"operation":"completion","failed_attempts":"2","processing_lease_at":"old",'
                            '"config":{"execution_mode":"local"}}'::jsonb,
                            now()
                        ),
                        (
                            'provider', 'processing', 1, 0,
                            '{"operation":"completion","config":{"execution_mode":"provider_batch"}}'::jsonb,
                            now()
                        ),
                        (
                            'request', 'processing', 1, 0,
                            '{"operation":"conversation_compression","config":{"managed_by":"request_task"}}'::jsonb,
                            now()
                        ),
                        (
                            'legacy-goal-recheck', 'queued', 0, 0,
                            jsonb_build_object(
                                'operation', 'goal_system_recheck',
                                'tenant_id', 'migration-test',
                                'idempotency_key', 'goal_system_recheck:goal-1:root-call-1',
                                'config', jsonb_build_object(
                                    'background_auth_mode', 'internal_proxy',
                                    'conversation_id', 'conversation-1',
                                    'goal_id', 'goal-1',
                                    'continuation_id', 'continuation-1',
                                    'root_call_id', 'root-call-1',
                                    'idempotency_key', 'goal_system_recheck:goal-1:root-call-1'
                                )
                            ),
                            NULL
                        );

                    UPDATE batch_jobs
                    SET run_after = TIMESTAMPTZ '2030-01-02 03:04:05+00'
                    WHERE id = 'legacy-goal-recheck';

                    INSERT INTO batch_job_items (job_id, item_index, item_data, status, result, processed_at)
                    VALUES
                        ('local', 0, '{}'::jsonb, 'completed', jsonb_build_object('ok', true), now()),
                        ('local', 1, '{}'::jsonb, 'processing', jsonb_build_object('partial', true), NULL),
                        ('provider', 0, '{}'::jsonb, 'processing', jsonb_build_object('partial', true), NULL),
                        ('request', 0, '{}'::jsonb, 'pending', NULL, NULL)
                    """
                )
            )
        engine.dispose()
        await _upgrade(database_url, "0169_batch_job_claim_fencing")
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
                "0169_batch_job_claim_fencing"
            )
            columns = {column["name"] for column in sa.inspect(connection).get_columns("batch_jobs")}
            assert {
                "claim_token",
                "claim_generation",
                "claim_started_at",
                "claim_owner_id",
                "lease_expires_at",
                "heartbeat_at",
                "failed_attempts",
                "abandonment_reason",
            } <= columns
            assert "ck_batch_jobs_processing_claim_complete" in {
                constraint["name"] for constraint in sa.inspect(connection).get_check_constraints("batch_jobs")
            }
            assert "idx_batch_jobs_processing_lease_expiry" in {
                index["name"] for index in sa.inspect(connection).get_indexes("batch_jobs")
            }

            jobs = {
                row.id: row
                for row in connection.execute(
                    sa.text(
                        """
                        SELECT id, status, processed_items, failed_attempts, abandonment_reason,
                               metadata ? 'processing_lease_at' AS has_legacy_lease,
                               metadata ? 'failed_attempts' AS has_legacy_attempts
                        FROM batch_jobs
                        ORDER BY id
                        """
                    )
                ).mappings()
            }
            assert jobs["local"] == {
                "id": "local",
                "status": "queued",
                "processed_items": 1,
                "failed_attempts": 2,
                "abandonment_reason": "claim_fencing_deployment",
                "has_legacy_lease": False,
                "has_legacy_attempts": False,
            }
            assert jobs["provider"]["status"] == "failed"
            assert jobs["provider"]["processed_items"] == 1
            assert jobs["provider"]["abandonment_reason"] == "provider_submission_outcome_unknown"
            assert jobs["request"]["status"] == "failed"
            assert jobs["request"]["processed_items"] == 1

            legacy_recheck = (
                connection.execute(
                    sa.text(
                        """
                        SELECT id, status, run_after, metadata
                        FROM batch_jobs
                        WHERE id = 'legacy-goal-recheck'
                        """
                    )
                )
                .mappings()
                .one()
            )
            assert legacy_recheck["id"] == "legacy-goal-recheck"
            assert legacy_recheck["status"] == "queued"
            assert legacy_recheck["run_after"].isoformat() == "2030-01-02T03:04:05+00:00"
            assert legacy_recheck["metadata"] == {
                "operation": "goal_timer",
                "tenant_id": "migration-test",
                "idempotency_key": "goal_system_recheck:goal-1:root-call-1",
                "config": {
                    "background_auth_mode": "internal_proxy",
                    "conversation_id": "conversation-1",
                    "goal_id": "goal-1",
                    "continuation_id": "continuation-1",
                    "root_call_id": "root-call-1",
                    "idempotency_key": "goal_system_recheck:goal-1:root-call-1",
                    "branch_id": "system_recheck",
                    "wake_reason": "system_recheck",
                    "wake_payload": {
                        "purpose": "System re-check: the previous turn ended without a declared next step.",
                        "root_call_id": "root-call-1",
                    },
                },
            }

            items = {
                (row.job_id, row.item_index): row
                for row in connection.execute(
                    sa.text(
                        """
                        SELECT job_id, item_index, status, result, error, processed_at
                        FROM batch_job_items
                        ORDER BY job_id, item_index
                        """
                    )
                ).mappings()
            }
            assert items[("local", 0)]["status"] == "completed"
            assert items[("local", 0)]["result"] == {"ok": True}
            assert items[("local", 1)]["status"] == "pending"
            assert items[("local", 1)]["result"] is None
            assert items[("local", 1)]["processed_at"] is None
            for job_id in ("provider", "request"):
                assert items[(job_id, 0)]["status"] == "failed"
                assert items[(job_id, 0)]["result"] is None
                assert items[(job_id, 0)]["error"]
                assert items[(job_id, 0)]["processed_at"] is not None
        engine.dispose()


@pytest.mark.asyncio
async def test_real_0182_to_0183_provider_poll_fencing_upgrade_and_guarded_downgrade() -> None:
    """The additive migration accepts old submitted rows and only downgrades after leases drain."""
    async with _disposable_migration_database() as database_url:
        await _upgrade(database_url, "0182_move_about_user_into_current_user")
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO batch_jobs (id, status, metadata)
                    VALUES (
                        'rolling-submitted',
                        'submitted',
                        '{"tenant_id":"migration-test","provider_batch":{"provider":"openai"}}'::jsonb
                    )
                    """
                )
            )
        engine.dispose()

        await _upgrade(database_url, "0183_provider_batch_poll_fencing")
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            columns = {column["name"] for column in sa.inspect(connection).get_columns("batch_jobs")}
            assert {
                "provider_poll_token",
                "provider_poll_generation",
                "provider_poll_started_at",
                "provider_poll_owner_id",
                "provider_poll_lease_expires_at",
                "provider_poll_heartbeat_at",
            } <= columns
            assert "ck_batch_jobs_provider_poll_claim_complete" in {
                constraint["name"] for constraint in sa.inspect(connection).get_check_constraints("batch_jobs")
            }
            assert "idx_batch_jobs_provider_poll_available" in {
                index["name"] for index in sa.inspect(connection).get_indexes("batch_jobs")
            }
            rolling_row = (
                connection.execute(
                    sa.text(
                        """
                    SELECT status, provider_poll_token, provider_poll_generation
                    FROM batch_jobs WHERE id = 'rolling-submitted'
                    """
                    )
                )
                .mappings()
                .one()
            )
            assert dict(rolling_row) == {
                "status": "submitted",
                "provider_poll_token": None,
                "provider_poll_generation": 0,
            }
            connection.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET provider_poll_token = gen_random_uuid(),
                        provider_poll_generation = 1,
                        provider_poll_started_at = NOW(),
                        provider_poll_owner_id = 'migration-test-worker',
                        provider_poll_lease_expires_at = NOW() + INTERVAL '1 minute',
                        provider_poll_heartbeat_at = NOW()
                    WHERE id = 'rolling-submitted'
                    """
                )
            )
        engine.dispose()

        returncode, output = await _run_alembic(database_url, "downgrade", "0182_move_about_user_into_current_user")
        assert returncode != 0
        assert "requires submitted provider poll leases to be drained" in output

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET provider_poll_token = NULL,
                        provider_poll_started_at = NULL,
                        provider_poll_owner_id = NULL,
                        provider_poll_lease_expires_at = NULL,
                        provider_poll_heartbeat_at = NULL
                    WHERE id = 'rolling-submitted'
                    """
                )
            )
        engine.dispose()

        returncode, output = await _run_alembic(database_url, "downgrade", "0182_move_about_user_into_current_user")
        assert returncode == 0, output
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
                "0182_move_about_user_into_current_user"
            )
            columns = {column["name"] for column in sa.inspect(connection).get_columns("batch_jobs")}
            assert "provider_poll_token" not in columns
            assert (
                connection.scalar(sa.text("SELECT status FROM batch_jobs WHERE id = 'rolling-submitted'"))
                == "submitted"
            )
        engine.dispose()


@pytest.mark.asyncio
async def test_real_legacy_0182_monthly_spend_marker_upgrades_to_current_head() -> None:
    """A tenant stamped by the retired 0182 migration needs no manual repair."""
    async with _disposable_migration_database() as database_url:
        await _upgrade(database_url, "0181_merge_artifact_mdx_head")
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE llm_monthly_spend (id integer PRIMARY KEY)"))
        engine.dispose()

        returncode, output = await _run_alembic(database_url, "stamp", "0182_llm_monthly_spend")
        assert returncode == 0, output
        await _upgrade(database_url, "head")

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            # Compare against the lineage's own head rather than a literal, so
            # this keeps asserting "the upgrade reached head" as migrations are
            # added instead of failing on every new revision.
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _script_head()
            assert sa.inspect(connection).has_table("llm_monthly_spend")
        engine.dispose()


def test_migration_rejects_malformed_legacy_retry_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Structured legacy corruption must block deployment instead of being normalized."""
    migration = importlib.reload(importlib.import_module("migrations.versions.0169_batch_job_claim_fencing"))
    engine = sa.create_engine(_sync_url())

    with pytest.raises(sa.exc.DBAPIError), engine.begin() as connection:
        _create_legacy_batch_tables(connection)
        connection.execute(
            sa.text(
                """
                    INSERT INTO batch_jobs (id, status, metadata)
                    VALUES ('malformed', 'queued', '{"failed_attempts":"not-an-integer"}'::jsonb)
                    """
            )
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()

    engine.dispose()


@pytest.mark.parametrize("operation", ["tool_async", "goal_check_now", "goal_timer"])
def test_migration_rejects_undrained_async_attempt(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0169_batch_job_claim_fencing"))
    engine = sa.create_engine(_sync_url())

    with pytest.raises(sa.exc.DBAPIError), engine.begin() as connection:
        _create_legacy_batch_tables(connection)
        connection.execute(
            sa.text(
                """
                INSERT INTO batch_jobs (id, status, metadata, started_at)
                VALUES (
                    'active-async',
                    'processing',
                    jsonb_build_object('operation', CAST(:operation AS text), 'config', '{}'::jsonb),
                    now()
                )
                """
            ),
            {"operation": operation},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()

    engine.dispose()


def test_migration_refuses_lossy_downgrade() -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0169_batch_job_claim_fencing"))

    with pytest.raises(RuntimeError, match="cannot be downgraded safely"):
        migration.downgrade()
