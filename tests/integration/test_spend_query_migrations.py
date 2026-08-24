"""PostgreSQL proof for the budget preflight's spend-read schema.

The pre-dispatch spend read runs once per LLM call. ``0208`` replaces its
tenant-month ledger scan with a trigger-maintained counter, so these tests
assert against the live catalog and the live trigger on a disposable migrated
database rather than against a hand-built schema.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import importlib
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from app.endpoints.usage import _usage_user_id
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.llm_usage_writer import insert_llm_usage_event_in_session
from framework.billing.monthly_spend import month_spend_by_principal
from framework.database.connection import _tenant_database_registry, get_database, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.llm import litellm_service
from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE
from framework.services.outbox_service import enqueue_outbox

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ROOT = Path(__file__).resolve().parents[2]
_REVISION_BEFORE_COUNTER = "0206_repair_retired_prompt_assignments"
# The module's schema window is [0206..0208]: it proves 0208's counter arrives,
# leaves, and backfills correctly. Later revisions are deliberately excluded --
# 0209 is one-way (its downgrade raises after dropping column values), so a
# head-migrated database could never downgrade back into this window at all.
_COUNTER_REVISION = "0208_tenant_month_spend_counter"
_COUNTER_TRIGGER = "llm_usage_events_tenant_month_spend"
_IMMUTABILITY_TRIGGER = "llm_usage_events_counter_inputs_immutable"

# (tenant_name, month ISO date, user_id, principal_type) -- the counter's key.
_CounterKey = tuple[str, str, str, str]

# The month-to-date read the budget preflight ran before 0208. Kept verbatim as
# the parity oracle so the counter can be compared against the ledger itself.
_LEDGER_SCAN_ORACLE = sa.text(
    """
    WITH monthly_spend AS (
        SELECT
            total_cost_usd AS cost_usd,
            user_id
            FROM llm_usage_events
            WHERE tenant_name = :tenant
              AND created_at >= :month_since

        UNION ALL

        SELECT
            pending.usage_total_cost_usd AS cost_usd,
            pending.usage_user_id AS user_id
            FROM (
                SELECT DISTINCT ON (outbox.usage_event_key)
                    outbox.usage_event_key,
                    outbox.usage_total_cost_usd,
                    outbox.usage_user_id
                FROM persistence_outbox outbox
                WHERE outbox.handler = :usage_handler
                  AND outbox.usage_created_at >= :month_since
                  AND outbox.usage_tenant_name = :tenant
                  AND outbox.usage_event_key IS NOT NULL
                ORDER BY outbox.usage_event_key, outbox.created_at, outbox.id
            ) pending
            WHERE NOT EXISTS (
                SELECT 1
                FROM llm_usage_events landed
                WHERE landed.tenant_name = :tenant
                  AND landed.usage_event_key = pending.usage_event_key
              )
    )
    SELECT
        COALESCE(SUM(cost_usd), 0) AS tenant_spend_usd,
        COALESCE(SUM(cost_usd) FILTER (WHERE user_id = :user_id), 0) AS user_spend_usd
    FROM monthly_spend
    """
)

# The per-principal read the admin enforcement diagnostics ran before it moved
# onto the counter. Kept verbatim as the parity oracle for that endpoint.
_USAGE_DIAGNOSTICS_ORACLE = sa.text(
    """
    WITH recorded AS (
        SELECT
            user_id,
            COALESCE(principal_type, 'system') AS principal_type,
            COALESCE(SUM(total_cost_usd), 0) AS cost_usd
        FROM llm_usage_events
        WHERE tenant_name = :tenant
          AND created_at >= :month_since
        GROUP BY user_id, COALESCE(principal_type, 'system')
    ),
    pending_events AS (
        SELECT DISTINCT ON (outbox.usage_event_key)
            outbox.usage_event_key,
            outbox.usage_user_id AS user_id,
            COALESCE(outbox.usage_principal_type, 'system') AS principal_type,
            outbox.usage_total_cost_usd AS cost_usd
        FROM persistence_outbox outbox
        WHERE outbox.handler = :usage_handler
          AND outbox.usage_created_at >= :month_since
          AND outbox.usage_tenant_name = :tenant
          AND outbox.usage_event_key IS NOT NULL
          AND NOT EXISTS (
            SELECT 1
            FROM llm_usage_events landed
            WHERE landed.tenant_name = :tenant
              AND landed.usage_event_key = outbox.usage_event_key
          )
        ORDER BY outbox.usage_event_key, outbox.created_at, outbox.id
    ),
    pending AS (
        SELECT
            user_id,
            principal_type,
            SUM(cost_usd) AS cost_usd
        FROM pending_events
        GROUP BY user_id, principal_type
    ),
    combined AS (
        SELECT user_id, principal_type, cost_usd AS recorded_cost_usd, 0::DOUBLE PRECISION AS pending_cost_usd
        FROM recorded
        UNION ALL
        SELECT user_id, principal_type, 0::DOUBLE PRECISION AS recorded_cost_usd, cost_usd AS pending_cost_usd
        FROM pending
    )
    SELECT
        user_id,
        principal_type,
        COALESCE(SUM(recorded_cost_usd), 0) AS recorded_cost_usd,
        COALESCE(SUM(pending_cost_usd), 0) AS pending_cost_usd
    FROM combined
    GROUP BY user_id, principal_type
    """
)

_MISSING_DATABASE_PREREQUISITE = (
    "Prerequisite missing: this test provisions a disposable PostgreSQL database, so it needs DATABASE_URL "
    "to point at a reachable PostgreSQL server with permission to CREATE DATABASE."
)


def _run_alembic(tenant: str, *arguments: str) -> None:
    """Drive Alembic against one disposable database the way deploys do."""
    provisioner = TenantProvisioner()
    sync_url = provisioner._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    environment = os.environ.copy()
    environment["DATABASE_URL"] = sync_url
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=str(_ROOT),
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"alembic {' '.join(arguments)} failed:\n{completed.stdout}\n{completed.stderr}")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def spend_schema_database() -> AsyncIterator[str]:
    """Provision one throwaway database migrated to the module's 0208 window."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail(_MISSING_DATABASE_PREREQUISITE)

    tenant = f"spendfix_{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    created = False
    try:
        created = await provisioner.create_database(tenant)
        if not created:
            raise RuntimeError(f"Disposable spend-schema database already exists: {tenant}")
        await asyncio.to_thread(_run_alembic, tenant, "upgrade", _COUNTER_REVISION)
        yield tenant
    finally:
        if created:
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            if not result.database_dropped:
                raise RuntimeError(f"Disposable spend-schema database was not dropped: {tenant}")


@pytest_asyncio.fixture(loop_scope="module", autouse=True)
async def empty_usage_tables(spend_schema_database: str) -> AsyncIterator[None]:
    """Start every test from an empty ledger, outbox, and counter."""
    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM llm_usage_events"))
            await session.execute(sa.text("DELETE FROM persistence_outbox"))
            await session.execute(sa.text("DELETE FROM tenant_month_spend"))
            await session.commit()
    yield


def _usage_event(
    *,
    tenant: str,
    usage_event_key: str,
    user_id: str | None,
    total_cost_usd: float,
    created_at: datetime,
) -> LlmUsageOutboxPayload:
    """Build one durable usage event the way the production writer receives it."""
    return LlmUsageOutboxPayload(
        usage_event_key=usage_event_key,
        created_at=created_at,
        tenant_name=tenant,
        user_id=user_id,
        principal_type="human" if user_id is not None else "system",
        agent_id=None,
        agent_name=None,
        conversation_id=None,
        call_id=None,
        provider="openai",
        model_name="openai/gpt-5.4",
        input_tokens=10,
        output_tokens=5,
        cached_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        input_cost_usd=0.0,
        output_cost_usd=0.0,
        cached_cost_usd=0.0,
        cache_write_cost_usd=0.0,
        total_cost_usd=total_cost_usd,
        pricing_version="2026-08-23",
        pricing_basis={},
        duration_ms=12,
        success=True,
        error_type=None,
        metadata={},
    )


async def _record_usage_events(tenant: str, events: list[LlmUsageOutboxPayload]) -> list[bool]:
    """Write events through the real ledger writer, one transaction per event."""
    written: list[bool] = []
    async with tenant_context(tenant):
        database = await get_database()
        for event in events:
            async with database.async_session_factory() as session:
                written.append(await insert_llm_usage_event_in_session(session, event))
                await session.commit()
    return written


async def _counter_rows(tenant: str) -> dict[_CounterKey, Decimal]:
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            result = await session.execute(
                sa.text("SELECT tenant_name, month, user_id, principal_type, total_cost_usd FROM tenant_month_spend")
            )
            return {
                (row.tenant_name, row.month.isoformat(), row.user_id, row.principal_type): row.total_cost_usd
                for row in result.all()
            }


async def _ledger_group_sums(tenant: str) -> dict[_CounterKey, Decimal]:
    """Aggregate the whole ledger the way the backfill does, for exact comparison."""
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT
                        tenant_name,
                        DATE_TRUNC('month', created_at AT TIME ZONE 'UTC')::date AS month,
                        COALESCE(user_id, '') AS user_id,
                        principal_type,
                        SUM(total_cost_usd) AS total_cost_usd
                    FROM llm_usage_events
                    GROUP BY 1, 2, 3, 4
                    """
                )
            )
            return {
                (row.tenant_name, row.month.isoformat(), row.user_id, row.principal_type): row.total_cost_usd
                for row in result.all()
            }


async def _relation_exists(tenant: str, relation: str) -> bool:
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            return bool(await session.scalar(sa.text(f"SELECT to_regclass('public.{relation}') IS NOT NULL")))


async def _trigger_exists(tenant: str, trigger: str) -> bool:
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            return bool(
                await session.scalar(
                    sa.text("SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = :trigger AND NOT tgisinternal)"),
                    {"trigger": trigger},
                )
            )


@pytest.mark.asyncio(loop_scope="module")
async def test_tenant_month_spend_counter_round_trips_with_its_revision(spend_schema_database: str) -> None:
    """The counter table, both triggers, and both functions arrive and leave with 0208."""
    assert await _relation_exists(spend_schema_database, "tenant_month_spend")
    assert await _trigger_exists(spend_schema_database, _COUNTER_TRIGGER)
    assert await _trigger_exists(spend_schema_database, _IMMUTABILITY_TRIGGER)

    await asyncio.to_thread(_run_alembic, spend_schema_database, "downgrade", _REVISION_BEFORE_COUNTER)
    try:
        assert not await _relation_exists(spend_schema_database, "tenant_month_spend")
        assert not await _trigger_exists(spend_schema_database, _COUNTER_TRIGGER)
        assert not await _trigger_exists(spend_schema_database, _IMMUTABILITY_TRIGGER)
        async with tenant_context(spend_schema_database):
            database = await get_database()
            async with database.async_session_factory() as session:
                assert await session.scalar(sa.text("SELECT to_regprocedure('apply_tenant_month_spend()')")) is None
                assert (
                    await session.scalar(sa.text("SELECT to_regprocedure('reject_tenant_month_spend_input_change()')"))
                    is None
                )
    finally:
        await asyncio.to_thread(_run_alembic, spend_schema_database, "upgrade", _COUNTER_REVISION)

    assert await _relation_exists(spend_schema_database, "tenant_month_spend")
    assert await _trigger_exists(spend_schema_database, _COUNTER_TRIGGER)
    assert await _trigger_exists(spend_schema_database, _IMMUTABILITY_TRIGGER)


@pytest.mark.asyncio(loop_scope="module")
async def test_ledger_insert_bumps_the_counter_in_the_same_transaction(spend_schema_database: str) -> None:
    """The counter moves with the ledger insert, and rolls back with it."""
    now = datetime.now(timezone.utc)
    month = datetime(now.year, now.month, 1, tzinfo=timezone.utc).date()
    event = _usage_event(
        tenant=spend_schema_database,
        usage_event_key="same-transaction",
        user_id="auth0|alice",
        total_cost_usd=0.25,
        created_at=now,
    )

    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            assert await insert_llm_usage_event_in_session(session, event) is True
            uncommitted = await session.scalar(
                sa.text(
                    "SELECT total_cost_usd FROM tenant_month_spend "
                    "WHERE tenant_name = :tenant AND month = :month AND user_id = :user_id"
                ),
                {"tenant": spend_schema_database, "month": month, "user_id": "auth0|alice"},
            )
            assert uncommitted == Decimal("0.25000000")
            await session.rollback()

    assert await _counter_rows(spend_schema_database) == {}


@pytest.mark.asyncio(loop_scope="module")
async def test_conflict_suppressed_duplicate_insert_bumps_nothing(spend_schema_database: str) -> None:
    """A retried outbox apply is suppressed by ON CONFLICT, so the trigger never fires for it."""
    now = datetime.now(timezone.utc)
    month = datetime(now.year, now.month, 1, tzinfo=timezone.utc).date().isoformat()
    event = _usage_event(
        tenant=spend_schema_database,
        usage_event_key="retried-outbox-apply",
        user_id="auth0|alice",
        total_cost_usd=0.25,
        created_at=now,
    )

    assert await _record_usage_events(spend_schema_database, [event, event, event]) == [True, False, False]

    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            ledger_rows = await session.scalar(sa.text("SELECT COUNT(*) FROM llm_usage_events"))

    assert ledger_rows == 1
    assert await _counter_rows(spend_schema_database) == {
        (spend_schema_database, month, "auth0|alice", "human"): Decimal("0.25000000")
    }


@pytest.mark.asyncio(loop_scope="module")
async def test_budget_activation_style_update_is_still_allowed(spend_schema_database: str) -> None:
    """The guard must not break the only production UPDATE of the ledger.

    ``framework/budget/activation.py`` rewrites the ``budget_*`` and
    ``attribution_*`` columns of already-landed rows; none of them feed the
    counter, so that write has to keep working.
    """
    now = datetime.now(timezone.utc)
    event = _usage_event(
        tenant=spend_schema_database,
        usage_event_key="activation-target",
        user_id="auth0|alice",
        total_cost_usd=0.25,
        created_at=now,
    )
    assert await _record_usage_events(spend_schema_database, [event]) == [True]
    before = await _counter_rows(spend_schema_database)

    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            await session.execute(
                sa.text(
                    """
                    UPDATE llm_usage_events
                    SET budget_provider = 'default',
                        budget_subject_type = 'tenant',
                        budget_subject_id = tenant_name,
                        budget_subject_key = 'tenant:' || tenant_name,
                        attribution_provider = 'default',
                        attribution_subject_type = 'tenant',
                        attribution_subject_id = tenant_name,
                        attribution_subject_key = 'tenant:' || tenant_name,
                        operation_name = 'legacy'
                    WHERE tenant_name = :tenant
                    """
                ),
                {"tenant": spend_schema_database},
            )
            await session.commit()

    # The counter must be untouched: none of those columns are counter inputs.
    assert await _counter_rows(spend_schema_database) == before


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("total_cost_usd", "999.0"),
        ("user_id", "'auth0|someone-else'"),
        ("tenant_name", "'other-tenant'"),
        ("created_at", "created_at - INTERVAL '40 days'"),
        ("principal_type", "'service'"),
    ],
)
async def test_mutating_a_counter_input_is_refused(spend_schema_database: str, column: str, value: str) -> None:
    """Every column the counter read at INSERT must be frozen afterwards."""
    now = datetime.now(timezone.utc)
    event = _usage_event(
        tenant=spend_schema_database,
        usage_event_key=f"immutable-{column}",
        user_id="auth0|alice",
        total_cost_usd=0.25,
        created_at=now,
    )
    assert await _record_usage_events(spend_schema_database, [event]) == [True]
    before = await _counter_rows(spend_schema_database)

    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            with pytest.raises(DBAPIError, match="counter inputs are immutable|are immutable"):
                await session.execute(
                    sa.text(f"UPDATE llm_usage_events SET {column} = {value} WHERE tenant_name = :tenant"),
                    {"tenant": spend_schema_database},
                )
            await session.rollback()

    assert await _counter_rows(spend_schema_database) == before


def _backfilled_months(now: datetime) -> set[str]:
    """The two months 0208's backfill covers: the current one and the one before."""
    current = datetime(now.year, now.month, 1, tzinfo=timezone.utc).date()
    prior = (current - timedelta(days=1)).replace(day=1)
    return {current.isoformat(), prior.isoformat()}


@pytest.mark.asyncio(loop_scope="module")
async def test_backfill_reproduces_the_ledger_for_the_months_it_covers(spend_schema_database: str) -> None:
    """0208's backfill must equal a grouped SUM over its window, and stop at that window."""
    now = datetime.now(timezone.utc)
    events = [
        _usage_event(
            tenant=spend_schema_database,
            usage_event_key=f"backfill-{index}",
            user_id=None if index % 5 == 0 else f"auth0|user-{index % 3}",
            total_cost_usd=round(0.01 * (index + 1), 8),
            created_at=now - timedelta(days=31 * (index % 4)),
        )
        for index in range(40)
    ]

    # Drop the counter first so the ledger below is history the migration
    # inherits rather than rows the trigger already counted.
    await asyncio.to_thread(_run_alembic, spend_schema_database, "downgrade", _REVISION_BEFORE_COUNTER)
    try:
        assert not await _relation_exists(spend_schema_database, "tenant_month_spend")
        assert await _record_usage_events(spend_schema_database, events) == [True] * len(events)
        ledger = await _ledger_group_sums(spend_schema_database)
        backfilled = _backfilled_months(now)
        expected = {key: value for key, value in ledger.items() if key[1] in backfilled}
        skipped = {key for key in ledger if key[1] not in backfilled}
        assert len(expected) > 1
        # Without older months in the ledger, the scoping below proves nothing.
        assert skipped
    finally:
        await asyncio.to_thread(_run_alembic, spend_schema_database, "upgrade", _COUNTER_REVISION)

    assert await _counter_rows(spend_schema_database) == expected


class _StatementRecorder:
    """Stand-in for ``alembic.op`` that captures the SQL a migration would run."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement: object) -> None:
        self.statements.append(str(statement))


def _counter_backfill_sql() -> str:
    """Lift 0208's backfill out of the migration so this test runs the real statement."""
    module = importlib.import_module("migrations.versions.0208_tenant_month_spend_counter")
    recorder = _StatementRecorder()
    original_op = module.op
    module.op = recorder  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = original_op  # type: ignore[attr-defined]
    backfills = [
        statement
        for statement in recorder.statements
        if "INSERT INTO tenant_month_spend" in statement and "FROM llm_usage_events" in statement
    ]
    assert len(backfills) == 1, "0208 must have exactly one backfill statement"
    return backfills[0]


@pytest.mark.asyncio(loop_scope="module")
async def test_rerunning_the_backfill_over_a_populated_counter_assigns_rather_than_accumulates(
    spend_schema_database: str,
) -> None:
    """A re-applied 0208 must restate the counter, not double it.

    This is the property the migration's ``DO UPDATE SET total_cost_usd =
    EXCLUDED.total_cost_usd`` buys: the grouped SELECT is the complete truth for
    every key it emits, so restating is idempotent where accumulating would not
    be. A month outside the backfill window is seeded too, to show the restate
    touches only the keys it emits.
    """
    now = datetime.now(timezone.utc)
    events = [
        _usage_event(
            tenant=spend_schema_database,
            usage_event_key=f"rerun-{index}",
            user_id=None if index % 3 == 0 else f"auth0|user-{index % 2}",
            total_cost_usd=round(0.04 * (index + 1), 8),
            created_at=now - timedelta(minutes=index),
        )
        for index in range(9)
    ]
    # Counted by the trigger when it was inserted, but older than the backfill
    # window, so the re-run never emits its key.
    outside_window = _usage_event(
        tenant=spend_schema_database,
        usage_event_key="rerun-outside-window",
        user_id="auth0|ancient",
        total_cost_usd=7.5,
        created_at=now - timedelta(days=120),
    )
    assert await _record_usage_events(spend_schema_database, [*events, outside_window]) == [True] * (len(events) + 1)

    before = await _counter_rows(spend_schema_database)
    outside_key = next(key for key in before if key[2] == "auth0|ancient")
    assert outside_key[1] not in _backfilled_months(now)
    assert len(before) > 2

    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            await session.execute(sa.text(_counter_backfill_sql()))
            await session.commit()

    assert await _counter_rows(spend_schema_database) == before


@pytest.mark.asyncio(loop_scope="module")
async def test_counter_buckets_by_utc_month_under_a_non_utc_session(spend_schema_database: str) -> None:
    """The session's TimeZone must not move a row into a month enforcement never reads.

    The instant is one hour into the current UTC month, which is still the
    previous month's evening in New York. If the bucket followed the session
    calendar, this row's spend would be filed under a month the budget preflight
    never asks about -- so it would stop counting against the cap.
    """
    now = datetime.now(timezone.utc)
    month_start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    edge_instant = month_start + timedelta(hours=1)
    event = _usage_event(
        tenant=spend_schema_database,
        usage_event_key="utc-month-edge",
        user_id="auth0|alice",
        total_cost_usd=0.5,
        created_at=edge_instant,
    )

    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            await session.execute(sa.text("SET LOCAL TimeZone = 'America/New_York'"))
            session_month = await session.scalar(
                sa.text("SELECT DATE_TRUNC('month', CAST(:instant AS timestamptz))::date"),
                {"instant": edge_instant},
            )
            # Without disagreeing calendars there is nothing here to get wrong.
            assert session_month != month_start.date()
            assert await insert_llm_usage_event_in_session(session, event) is True
            await session.commit()

    assert await _counter_rows(spend_schema_database) == {
        (spend_schema_database, month_start.date().isoformat(), "auth0|alice", "human"): Decimal("0.50000000")
    }

    # And the preflight, which asks for the UTC month, must still see the spend.
    async with tenant_context(spend_schema_database):
        spends = await litellm_service._recorded_monthly_usage_spends_in_current_tenant(
            spend_schema_database,
            "auth0|alice",
        )
    assert spends == (pytest.approx(0.5), pytest.approx(0.5))


async def _seed_landed_and_pending_spend(tenant: str, now: datetime) -> None:
    """Seed a month with landed spend, in-flight spend, and a prior month to exclude."""
    month_since = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    landed = [
        _usage_event(
            tenant=tenant,
            usage_event_key=f"landed-{index}",
            user_id=None if index % 4 == 0 else f"auth0|user-{index % 3}",
            total_cost_usd=round(0.017 * (index + 1), 8),
            created_at=now - timedelta(minutes=index),
        )
        for index in range(24)
    ]
    # A prior month must not leak into the current month's answer.
    stale = _usage_event(
        tenant=tenant,
        usage_event_key="last-month",
        user_id="auth0|user-1",
        total_cost_usd=99.0,
        created_at=month_since - timedelta(days=3),
    )
    assert await _record_usage_events(tenant, [*landed, stale]) == [True] * (len(landed) + 1)

    pending = [
        _usage_event(
            tenant=tenant,
            usage_event_key=f"pending-{index}",
            user_id=None if index % 3 == 0 else f"auth0|user-{index % 3}",
            total_cost_usd=round(0.031 * (index + 1), 8),
            created_at=now - timedelta(seconds=index),
        )
        for index in range(6)
    ]
    async with tenant_context(tenant):
        for event in pending:
            await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, event.to_payload(), apply_inline=False)
        # One outbox row whose event already landed: it must be counted once,
        # by the counter, and not again as pending spend.
        await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, landed[0].to_payload(), apply_inline=False)


@pytest.mark.asyncio(loop_scope="module")
async def test_counter_read_matches_the_ledger_scan_it_replaced(spend_schema_database: str) -> None:
    """The rewritten read must equal the old month-scan, in-flight outbox spend included."""
    now = datetime.now(timezone.utc)
    month_since = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    await _seed_landed_and_pending_spend(spend_schema_database, now)

    for user_id in (None, "auth0|user-0", "auth0|user-1", "auth0|user-2", "auth0|nobody"):
        async with tenant_context(spend_schema_database):
            database = await get_database()
            async with database.async_session_factory() as session:
                oracle = (
                    await session.execute(
                        _LEDGER_SCAN_ORACLE,
                        {
                            "tenant": spend_schema_database,
                            "user_id": user_id,
                            "month_since": month_since,
                            "usage_handler": HANDLER_RECORD_LLM_USAGE,
                        },
                    )
                ).one()
            actual = await litellm_service._recorded_monthly_usage_spends_in_current_tenant(
                spend_schema_database,
                user_id,
            )

        assert actual == (
            pytest.approx(float(oracle.tenant_spend_usd)),
            pytest.approx(float(oracle.user_spend_usd)),
        ), f"spend parity broke for user_id={user_id!r}"

    # The oracle is only meaningful if the fixture actually produced spend.
    assert actual[0] > 0


@pytest.mark.asyncio(loop_scope="module")
async def test_admin_diagnostics_rows_match_the_ledger_scan_they_replaced(spend_schema_database: str) -> None:
    """The enforcement diagnostics read the counter now; its per-principal answer must not move.

    Compared through ``_usage_user_id``, the mapping the endpoint itself applies:
    the counter stores an unattributed principal as ``''`` where the ledger scan
    returned ``NULL``, and the endpoint collapses both to ``None``.
    """
    now = datetime.now(timezone.utc)
    month_since = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    await _seed_landed_and_pending_spend(spend_schema_database, now)

    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            oracle_rows = (
                (
                    await session.execute(
                        _USAGE_DIAGNOSTICS_ORACLE,
                        {
                            "tenant": spend_schema_database,
                            "month_since": month_since,
                            "usage_handler": HANDLER_RECORD_LLM_USAGE,
                        },
                    )
                )
                .mappings()
                .all()
            )
            actual_rows = await month_spend_by_principal(
                session,
                tenant_name=spend_schema_database,
                month_start=month_since,
            )

    expected = {
        (_usage_user_id(row["user_id"]), row["principal_type"]): (
            pytest.approx(float(row["recorded_cost_usd"])),
            pytest.approx(float(row["pending_cost_usd"])),
        )
        for row in oracle_rows
    }
    actual = {
        (_usage_user_id(row.user_id), row.principal_type): (row.recorded_cost_usd, row.pending_cost_usd)
        for row in actual_rows
    }
    assert actual == expected
    # Both a human and a system principal must be present, or the principal_type
    # key this rewrite added would be untested.
    assert {principal_type for _, principal_type in actual} == {"human", "system"}


@pytest.mark.asyncio(loop_scope="module")
async def test_both_month_spend_readers_agree_on_the_same_ledger(spend_schema_database: str) -> None:
    """The budget preflight and the admin diagnostics answer one question, so they must agree."""
    now = datetime.now(timezone.utc)
    month_since = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    await _seed_landed_and_pending_spend(spend_schema_database, now)

    async with tenant_context(spend_schema_database):
        database = await get_database()
        async with database.async_session_factory() as session:
            diagnostics = await month_spend_by_principal(
                session,
                tenant_name=spend_schema_database,
                month_start=month_since,
            )

    diagnostics_tenant_total = sum(row.recorded_cost_usd + row.pending_cost_usd for row in diagnostics)
    assert diagnostics_tenant_total > 0

    for user_id in (None, "auth0|user-0", "auth0|user-1", "auth0|user-2", "auth0|nobody"):
        async with tenant_context(spend_schema_database):
            preflight = await litellm_service._recorded_monthly_usage_spends_in_current_tenant(
                spend_schema_database,
                user_id,
            )
        diagnostics_user_total = sum(
            row.recorded_cost_usd + row.pending_cost_usd for row in diagnostics if row.user_id == user_id
        )
        assert preflight == (
            pytest.approx(diagnostics_tenant_total),
            pytest.approx(diagnostics_user_total),
        ), f"the two month-spend readers disagree for user_id={user_id!r}"
