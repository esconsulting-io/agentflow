"""PostgreSQL proof for claim-fencing migration classification and item repair."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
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


# The revision directly below the cost-precision migration. It cannot be any
# lower: this stack was renumbered onto the tenant-month-spend tip, which put
# the one-way 0209 between it and everything older, so a downgrade that aimed
# past 0210 would abort inside 0209 rather than reach its target.
_REVISION_BELOW_COST_PRECISION = "0210_snapshot_capture_reason"

_COST_COLUMNS = {
    "budget_counter_events": ("actual_cost_usd",),
    "budget_monthly_balances": ("committed_cost_usd",),
    "budget_operation_counters": ("actual_cost_usd",),
    "budget_operations": ("actual_cost_usd",),
    "conversations": ("total_cost_usd",),
    "llm_usage_events": (
        "input_cost_usd",
        "output_cost_usd",
        "cached_cost_usd",
        "cache_write_cost_usd",
        "total_cost_usd",
    ),
    "persistence_outbox": ("usage_total_cost_usd",),
    "usage_daily_rollups": ("total_cost_usd", "embedding_cost_usd"),
}

_LEGACY_COST_TYPES = {
    (table_name, column_name): (14, 8)
    for table_name, column_names in _COST_COLUMNS.items()
    for column_name in column_names
}
_LEGACY_COST_TYPES.update(
    {
        ("budget_counter_events", "actual_cost_usd"): (20, 8),
        ("budget_monthly_balances", "committed_cost_usd"): (20, 8),
        ("budget_operation_counters", "actual_cost_usd"): (20, 8),
        ("budget_operations", "actual_cost_usd"): (20, 8),
        ("conversations", "total_cost_usd"): (20, 8),
        ("usage_daily_rollups", "total_cost_usd"): (20, 8),
        ("usage_daily_rollups", "embedding_cost_usd"): (20, 8),
    }
)


def _reflected_cost_types(connection: sa.Connection) -> dict[tuple[str, str], sa.Numeric]:
    inspector = sa.inspect(connection)
    reflected: dict[tuple[str, str], sa.Numeric] = {}
    for table_name, column_names in _COST_COLUMNS.items():
        columns = {column["name"]: column for column in inspector.get_columns(table_name)}
        for column_name in column_names:
            reflected[(table_name, column_name)] = columns[column_name]["type"]
    return reflected


_USAGE_COST_ROW_SQL = sa.text(
    """
    INSERT INTO llm_usage_events (
        tenant_name,
        principal_type,
        provider,
        model_name,
        input_cost_usd,
        output_cost_usd,
        cached_cost_usd,
        cache_write_cost_usd,
        total_cost_usd,
        pricing_version
    ) VALUES (
        'migration-test',
        'system',
        'openrouter',
        'test/model',
        :component_cost,
        :component_cost,
        :component_cost,
        :component_cost,
        :total_cost,
        'migration-test'
    )
    """
)

# 0208 freezes these against UPDATE once the counter has read them, so a
# fixture can only change one by replacing the row it belongs to.
_COUNTER_INPUT_COST_COLUMNS = frozenset({("llm_usage_events", "total_cost_usd")})


def _insert_usage_cost_row(connection: sa.Connection, *, component_cost: Decimal, total_cost: Decimal) -> None:
    connection.execute(_USAGE_COST_ROW_SQL, {"component_cost": component_cost, "total_cost": total_cost})


def _set_cost_value(connection: sa.Connection, table_name: str, column_name: str, cost: Decimal) -> None:
    """Put ``cost`` into one cost column, whatever guards that column.

    Most cost columns take a plain UPDATE. ``llm_usage_events.total_cost_usd``
    is a counter input that 0208 makes immutable, so the row is replaced
    instead -- DELETE is deliberately left open for exactly this.
    """
    if (table_name, column_name) not in _COUNTER_INPUT_COST_COLUMNS:
        connection.execute(sa.text(f"UPDATE {table_name} SET {column_name} = :cost"), {"cost": cost})
        return
    connection.execute(sa.text("DELETE FROM llm_usage_events WHERE tenant_name = 'migration-test'"))
    _insert_usage_cost_row(connection, component_cost=Decimal("0"), total_cost=cost)


def _insert_cost_rows(
    connection: sa.Connection,
    *,
    usage_cost: Decimal,
    conversation_cost: Decimal,
    budget_cost: Decimal,
) -> None:
    connection.execute(
        sa.text("INSERT INTO conversations (id, title, total_cost_usd) VALUES (:id, :title, :cost)"),
        {"id": "precision-migration", "title": "Precision migration", "cost": conversation_cost},
    )
    _insert_usage_cost_row(connection, component_cost=usage_cost, total_cost=usage_cost)
    connection.execute(
        sa.text(
            """
            INSERT INTO budget_subjects (subject_key, provider, subject_type, subject_id)
            VALUES (repeat('a', 64), 'migration-test', 'tenant', 'migration-test')
            """
        )
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO budget_dimension_sets (dimension_set_key, schema_version, dimensions)
            VALUES (repeat('b', 64), 1, '{}'::jsonb)
            """
        )
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO budget_reporting_lineages (lineage_key, schema_version, lineage_document)
            VALUES (repeat('c', 64), 1, '[]'::jsonb)
            """
        )
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO budget_monthly_balances (
                period_start, counter_key, subject_key, counter_kind,
                dimension_set_key, monthly_cap_usd, policy_fingerprint,
                committed_cost_usd
            ) VALUES (
                date_trunc('month', CURRENT_DATE)::date, repeat('d', 64),
                repeat('a', 64), 'tenant', repeat('b', 64),
                999999999999.99999999, repeat('e', 64), :cost
            )
            """
        ),
        {"cost": budget_cost},
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO budget_operations (
                period_start, operation_id, event_key, tenant_shard_key,
                subject_key, attribution_subject_key, state, policy_id,
                policy_version, policy_digest, pricing_version, redis_epoch,
                reservation_token, reserved_cost_usd, actual_cost_usd,
                outcome_certainty, expires_at
            ) VALUES (
                date_trunc('month', CURRENT_DATE)::date,
                '00000000-0000-0000-0000-000000000202', 'migration-test', repeat('1', 64),
                repeat('a', 64), repeat('a', 64), 'settled', 'migration-test',
                1, repeat('f', 64), 'migration-test', 1,
                '00000000-0000-0000-0000-000000000203', 1, :cost,
                'billable', now() + interval '1 hour'
            )
            """
        ),
        {"cost": budget_cost},
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO budget_operation_counters (
                period_start, operation_id, counter_key, counter_generation,
                redis_epoch, grant_sequence_watermark, reservation_digest,
                reserved_cost_usd, actual_cost_usd
            ) VALUES (
                date_trunc('month', CURRENT_DATE)::date,
                '00000000-0000-0000-0000-000000000202', repeat('d', 64),
                1, 1, 0, repeat('2', 64), 1, :cost
            )
            """
        ),
        {"cost": budget_cost},
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO budget_counter_events (
                period_start, operation_id, counter_key, redis_epoch,
                counter_generation, event_kind, reserved_cost_usd, actual_cost_usd
            ) VALUES (
                date_trunc('month', CURRENT_DATE)::date,
                '00000000-0000-0000-0000-000000000202', repeat('d', 64),
                1, 1, 'settled', 1, :cost
            )
            """
        ),
        {"cost": budget_cost},
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO usage_daily_rollups (
                usage_day, rollup_schema, lineage_key, subject_key,
                attribution_subject_key, dimension_set_key,
                total_cost_usd, embedding_cost_usd
            ) VALUES (
                CURRENT_DATE, 'total', repeat('c', 64), repeat('a', 64),
                repeat('a', 64), repeat('b', 64), :cost, :cost
            )
            """
        ),
        {"cost": budget_cost},
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO persistence_outbox (handler, payload, usage_total_cost_usd)
            VALUES ('migration-test', '{}'::jsonb, :cost)
            """
        ),
        {"cost": usage_cost},
    )


def _assert_cost_rows(
    connection: sa.Connection,
    *,
    usage_cost: Decimal,
    conversation_cost: Decimal,
    budget_cost: Decimal,
) -> None:
    assert (
        connection.scalar(sa.text("SELECT total_cost_usd FROM conversations WHERE id = 'precision-migration'"))
        == conversation_cost
    )
    usage_row = connection.execute(
        sa.text(
            """
            SELECT input_cost_usd,
                   output_cost_usd,
                   cached_cost_usd,
                   cache_write_cost_usd,
                   total_cost_usd
            FROM llm_usage_events
            WHERE tenant_name = 'migration-test'
            """
        )
    ).one()
    assert tuple(usage_row) == (usage_cost,) * 5
    assert (
        connection.scalar(
            sa.text("SELECT usage_total_cost_usd FROM persistence_outbox WHERE handler = 'migration-test'")
        )
        == usage_cost
    )
    budget_values = {
        ("budget_monthly_balances", "committed_cost_usd"),
        ("budget_operations", "actual_cost_usd"),
        ("budget_operation_counters", "actual_cost_usd"),
        ("budget_counter_events", "actual_cost_usd"),
        ("usage_daily_rollups", "total_cost_usd"),
        ("usage_daily_rollups", "embedding_cost_usd"),
    }
    for table_name, column_name in budget_values:
        assert connection.scalar(sa.text(f"SELECT {column_name} FROM {table_name}")) == budget_cost


@pytest.mark.asyncio
async def test_0211_refuses_duplicate_provider_batch_identities_before_mutation() -> None:
    async with _disposable_migration_database() as database_url:
        await _upgrade(database_url, "0203_collapse_legacy_agent_lab_lane_origin")

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO batch_jobs (
                        id,
                        status,
                        total_items,
                        processed_items,
                        abandonment_reason,
                        metadata
                    )
                    VALUES
                        (
                            'duplicate-provider-batch-1',
                            'failed',
                            3,
                            3,
                            'provider_submission_outcome_unknown',
                            '{
                                "provider_batch": {
                                    "provider": "openai",
                                    "provider_batch_id": "batch-duplicate"
                                },
                                "provider_batch_submission": {}
                            }'::jsonb
                        ),
                        (
                            'duplicate-provider-batch-2',
                            'submitted',
                            1,
                            0,
                            NULL,
                            '{
                                "provider_batch": {
                                    "provider": "openai",
                                    "provider_batch_id": "batch-duplicate"
                                }
                            }'::jsonb
                        ),
                        (
                            'distinct-provider-batch',
                            'submitted',
                            1,
                            0,
                            NULL,
                            '{
                                "provider_batch": {
                                    "provider": "openai",
                                    "provider_batch_id": "batch-distinct"
                                }
                            }'::jsonb
                        )
                    """
                )
            )
            legacy_cost_types = {
                key: (column_type.precision, column_type.scale)
                for key, column_type in _reflected_cost_types(connection).items()
            }
            original_rows = connection.execute(
                sa.text(
                    """
                    SELECT id, status, processed_items, completed_at
                    FROM batch_jobs
                    WHERE id LIKE '%provider-batch%'
                    ORDER BY id
                    """
                )
            ).all()
        engine.dispose()

        returncode, output = await _run_alembic(
            database_url,
            "upgrade",
            "0211_exact_provider_cost_precision",
        )

        assert returncode != 0
        assert "1 duplicate non-null provider-batch identities" in output

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
                "0203_collapse_legacy_agent_lab_lane_origin"
            )
            assert (
                {
                    key: (column_type.precision, column_type.scale)
                    for key, column_type in _reflected_cost_types(connection).items()
                }
                == legacy_cost_types
                == _LEGACY_COST_TYPES
            )
            assert (
                connection.execute(
                    sa.text(
                        """
                    SELECT id, status, processed_items, completed_at
                    FROM batch_jobs
                    WHERE id LIKE '%provider-batch%'
                    ORDER BY id
                    """
                    )
                ).all()
                == original_rows
            )
            assert (
                connection.scalar(
                    sa.text(
                        """
                    SELECT to_regclass('public.uq_batch_jobs_provider_batch_identity')
                    """
                    )
                )
                is None
            )
        engine.dispose()


@pytest.mark.asyncio
async def test_0211_restarts_after_interrupted_concurrent_unique_index_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_migration_database() as database_url:
        await _upgrade(database_url, "0203_collapse_legacy_agent_lab_lane_origin")

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO batch_jobs (id, status, metadata)
                    VALUES
                        (
                            'interrupted-index-1',
                            'submitted',
                            '{"provider_batch":{"provider":"openai","provider_batch_id":"batch-race"}}'::jsonb
                        ),
                        (
                            'interrupted-index-2',
                            'submitted',
                            '{"provider_batch":{"provider":"openai","provider_batch_id":"batch-race"}}'::jsonb
                        )
                    """
                )
            )

        with (
            engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection,
            pytest.raises(sa.exc.IntegrityError),
        ):
            connection.execute(
                sa.text(
                    """
                    CREATE UNIQUE INDEX CONCURRENTLY uq_batch_jobs_provider_batch_identity
                    ON batch_jobs (
                        (metadata->'provider_batch'->>'provider'),
                        (metadata->'provider_batch'->>'provider_batch_id')
                    )
                    WHERE metadata->'provider_batch'->>'provider' IS NOT NULL
                      AND metadata->'provider_batch'->>'provider_batch_id' IS NOT NULL
                    """
                )
            )

        with engine.begin() as connection:
            interrupted_state = (
                connection.execute(
                    sa.text(
                        """
                        SELECT index_metadata.indisvalid, index_metadata.indisready
                        FROM pg_index AS index_metadata
                        JOIN pg_class AS index_relation
                          ON index_relation.oid = index_metadata.indexrelid
                        WHERE index_relation.relname = 'uq_batch_jobs_provider_batch_identity'
                        """
                    )
                )
                .mappings()
                .one()
            )
            assert not interrupted_state["indisvalid"] or not interrupted_state["indisready"]
            connection.execute(sa.text("DELETE FROM batch_jobs WHERE id = 'interrupted-index-2'"))
        engine.dispose()

        await _upgrade(database_url, "0211_exact_provider_cost_precision")

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            migration = importlib.reload(
                importlib.import_module("migrations.versions.0211_exact_provider_cost_precision")
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            rebuilt = migration._provider_batch_index_state()
            assert rebuilt is not None
            assert migration._is_exact_provider_batch_index(rebuilt)

            index_oid = connection.scalar(sa.text("SELECT 'uq_batch_jobs_provider_batch_identity'::regclass::oid"))
            migration._ensure_provider_batch_identity_index()
            assert (
                connection.scalar(sa.text("SELECT 'uq_batch_jobs_provider_batch_identity'::regclass::oid")) == index_oid
            )
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
                "0211_exact_provider_cost_precision"
            )
        engine.dispose()


@pytest.mark.asyncio
async def test_0211_cost_precision_downgrades_and_reupgrades_exact_values() -> None:
    usage_cost = Decimal("999999.12345678")
    conversation_cost = Decimal("999999999999.12345678")
    budget_cost = Decimal("123.12345678")
    async with _disposable_migration_database() as database_url:
        await _upgrade(database_url, "0201_merge_agent_top_p_and_lab_session_heads")
        await _upgrade(database_url, "0211_exact_provider_cost_precision")

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            assert all(
                column_type.precision is None and column_type.scale is None
                for column_type in _reflected_cost_types(connection).values()
            )
            _insert_cost_rows(
                connection,
                usage_cost=usage_cost,
                conversation_cost=conversation_cost,
                budget_cost=budget_cost,
            )
        engine.dispose()

        returncode, output = await _run_alembic(database_url, "downgrade", _REVISION_BELOW_COST_PRECISION)
        assert returncode == 0, output
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            reflected_types = _reflected_cost_types(connection)
            assert {
                key: (column_type.precision, column_type.scale) for key, column_type in reflected_types.items()
            } == _LEGACY_COST_TYPES
            _assert_cost_rows(
                connection,
                usage_cost=usage_cost,
                conversation_cost=conversation_cost,
                budget_cost=budget_cost,
            )
        engine.dispose()

        await _upgrade(database_url, "0211_exact_provider_cost_precision")
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            assert all(
                column_type.precision is None and column_type.scale is None
                for column_type in _reflected_cost_types(connection).values()
            )
            _assert_cost_rows(
                connection,
                usage_cost=usage_cost,
                conversation_cost=conversation_cost,
                budget_cost=budget_cost,
            )
        engine.dispose()


@pytest.mark.asyncio
async def test_0211_cost_precision_refuses_each_lossy_column_atomically() -> None:
    lossy_cost = Decimal("0.1234567891234567890123456789")
    async with _disposable_migration_database() as database_url:
        await _upgrade(database_url, "0211_exact_provider_cost_precision")

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            _insert_cost_rows(
                connection,
                usage_cost=Decimal("0"),
                conversation_cost=Decimal("0"),
                budget_cost=Decimal("0"),
            )
        engine.dispose()

        async def assert_downgrade_refused(table_name: str, column_name: str, cost: Decimal) -> None:
            engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
            with engine.begin() as connection:
                _set_cost_value(connection, table_name, column_name, cost)
            engine.dispose()

            returncode, output = await _run_alembic(database_url, "downgrade", _REVISION_BELOW_COST_PRECISION)
            assert returncode != 0
            assert f"{table_name}.{column_name}" in output

            engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
            with engine.begin() as connection:
                assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
                    "0211_exact_provider_cost_precision"
                )
                assert all(
                    column_type.precision is None and column_type.scale is None
                    for column_type in _reflected_cost_types(connection).values()
                )
                assert connection.scalar(sa.text(f"SELECT {column_name} FROM {table_name}")) == cost
                _set_cost_value(connection, table_name, column_name, Decimal("0"))
            engine.dispose()

        for table_name, column_names in _COST_COLUMNS.items():
            for column_name in column_names:
                await assert_downgrade_refused(table_name, column_name, lossy_cost)

        await assert_downgrade_refused(
            "llm_usage_events",
            "input_cost_usd",
            Decimal("1000000.00000000"),
        )
        await assert_downgrade_refused(
            "conversations",
            "total_cost_usd",
            Decimal("1000000000000.00000000"),
        )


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
