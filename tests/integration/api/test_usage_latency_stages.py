"""PostgreSQL-backed regressions for the usage latency-stage endpoint."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url

from app.asgi import app
import app.endpoints.usage as usage_endpoint
from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import get_database, set_current_tenant
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _github_actions_database_tenant() -> str:
    if os.getenv("GITHUB_ACTIONS") != "true":
        return ""
    database_url = os.getenv("DATABASE_URL", "")
    if not database_url:
        return ""
    return make_url(database_url).database or ""


TENANT = os.getenv("TENANT") or _github_actions_database_tenant()
_ALLOW_SYNCLY_TESTS = (
    os.getenv("ALLOW_USAGE_LATENCY_STAGES_TESTS_ON_SYNCLY") == "1" or os.getenv("GITHUB_ACTIONS") == "true"
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
    pytest.mark.skipif(
        not TENANT,
        reason="Explicit disposable TENANT required because execution_metrics rows are cleared",
    ),
    pytest.mark.skipif(
        TENANT.lower() == "syncly" and not _ALLOW_SYNCLY_TESTS,
        reason="Refusing to clear execution_metrics in TENANT=syncly without explicit opt-in",
    ),
]


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _cleanup_execution_metrics():
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.commit()
    yield
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.commit()


@pytest.fixture
def authed_client():
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="admin@example.com",
        tenant_name=TENANT,
        token_scopes=[],
        raw_token=None,
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    frozen_now = datetime(2026, 7, 19, 12, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen_now.replace(tzinfo=None)
            return frozen_now.astimezone(tz)

    monkeypatch.setattr(usage_endpoint, "datetime", FixedDateTime)
    return frozen_now


async def _insert_execution_metric(*, timestamp: datetime, duration_ms: float, execution_type: str = "agent") -> None:
    sql = sa.text(
        """
        INSERT INTO execution_metrics (id, call_id, execution_type, custom_metrics, timestamp)
        VALUES (:id, :call_id, :execution_type, CAST(:custom_metrics AS json), :timestamp)
        """
    )
    metric_id = uuid.uuid4().hex
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            sql,
            {
                "id": f"metric_{metric_id}",
                "call_id": f"call_{metric_id}",
                "execution_type": execution_type,
                "custom_metrics": json.dumps(
                    {
                        "latency_stages_ms": {
                            "model": duration_ms,
                            "non_numeric": "ignored",
                        }
                    }
                ),
                "timestamp": timestamp.astimezone(timezone.utc).replace(tzinfo=None),
            },
        )
        await session.commit()


@pytest.mark.asyncio
async def test_latency_stages_filters_every_range_and_aggregates_percentiles(
    authed_client: AsyncClient,
    frozen_clock: datetime,
) -> None:
    samples = [
        (datetime(2026, 7, 13, tzinfo=timezone.utc), 100.0),
        (datetime(2026, 7, 12, tzinfo=timezone.utc), 200.0),
        (datetime(2026, 6, 19, tzinfo=timezone.utc), 300.0),
        (datetime(2026, 4, 20, tzinfo=timezone.utc), 400.0),
    ]
    for timestamp, duration_ms in samples:
        await _insert_execution_metric(timestamp=timestamp, duration_ms=duration_ms)
    await _insert_execution_metric(
        timestamp=frozen_clock,
        duration_ms=999.0,
        execution_type="tool",
    )

    expected = {
        "7d": ("2026-07-13T00:00:00Z", 1, 100.0, 100.0, 100.0),
        "30d": ("2026-06-20T00:00:00Z", 2, 150.0, 150.0, 195.0),
        "90d": ("2026-04-21T00:00:00Z", 3, 200.0, 200.0, 290.0),
        "all": ("1970-01-01T00:00:00Z", 4, 250.0, 250.0, 385.0),
    }

    async with authed_client as client:
        for range_, (since, samples_count, average, p50, p95) in expected.items():
            response = await client.get("/api/v1/admin/usage/latency-stages", params={"range": range_})

            assert response.status_code == 200
            assert response.json() == {
                "range": range_,
                "since": since,
                "stages": [
                    {
                        "stage": "model",
                        "samples": samples_count,
                        "avg_duration_ms": average,
                        "p50_duration_ms": p50,
                        "p95_duration_ms": p95,
                    }
                ],
            }


@pytest.mark.asyncio
async def test_latency_stages_returns_typed_empty_response_for_every_range(
    authed_client: AsyncClient,
    frozen_clock: datetime,
) -> None:
    expected_since = {
        "7d": "2026-07-13T00:00:00Z",
        "30d": "2026-06-20T00:00:00Z",
        "90d": "2026-04-21T00:00:00Z",
        "all": "1970-01-01T00:00:00Z",
    }

    async with authed_client as client:
        for range_, since in expected_since.items():
            response = await client.get("/api/v1/admin/usage/latency-stages", params={"range": range_})

            assert response.status_code == 200
            assert response.json() == {"range": range_, "since": since, "stages": []}


@pytest.mark.asyncio
async def test_latency_stage_polls_share_metrics_gate_and_return_connections_after_lock_wait(
    authed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from framework.database.base import DatabaseConfig
    from framework.database.postgresql import PostgreSQLDatabase

    db = PostgreSQLDatabase(DatabaseConfig(database_type="postgresql", connection_string=os.environ["DATABASE_URL"]))
    await db.initialize()
    assert db.engine is not None

    async def local_database():
        return db

    monkeypatch.setattr(usage_endpoint, "get_database", local_database)
    # The gate shared across requests is opt-in (USAGE_METRICS_SHARED_GATE).
    monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_SHARED_GATE", True)
    held: set[int] = set()
    peak = 0
    occupied = asyncio.Event()
    stage_queries = 0

    def checkout(_connection, record, _proxy):
        nonlocal peak
        held.add(id(record))
        peak = max(peak, len(held))
        if len(held) == 4:
            occupied.set()

    def checkin(_connection, record):
        held.discard(id(record))

    def execute(_conn, _cursor, statement, _params, _context, _many):
        nonlocal stage_queries
        if "WITH stage_rows" in statement:
            stage_queries += 1

    tasks = []
    try:
        await _insert_execution_metric(timestamp=datetime.now(timezone.utc) - timedelta(days=20), duration_ms=42)
        async with db.async_session_factory() as blocker:
            await blocker.execute(sa.text("LOCK TABLE execution_metrics IN ACCESS EXCLUSIVE MODE"))
            sa.event.listen(db.engine.sync_engine, "checkout", checkout)
            sa.event.listen(db.engine.sync_engine, "checkin", checkin)
            sa.event.listen(db.engine.sync_engine, "before_cursor_execute", execute)
            # Include the actual /metrics helper's workers in the same load;
            # a separate stage-only semaphore would permit eight leases.
            tasks = [
                asyncio.create_task(
                    usage_endpoint._execute_usage_metric_query_batch(
                        db, [("metrics", sa.text("SELECT count(*) FROM execution_metrics"), {}, "one")]
                    )
                )
                for _ in range(4)
            ]
            tasks += [
                asyncio.create_task(authed_client.get("/api/v1/admin/usage/latency-stages", params={"range": range_}))
                for range_ in ["7d"] * 4 + ["all"] * 4
            ]
            await asyncio.wait_for(occupied.wait(), 5)
            await blocker.rollback()
            results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
            assert peak == 4
            assert stage_queries == 2
            assert held == set()
            for response in results[4:8]:
                assert response.status_code == 200
                assert response.json()["stages"] == []
            for response in results[8:]:
                assert response.status_code == 200
                assert response.json()["stages"] == [
                    {
                        "stage": "model",
                        "samples": 1,
                        "avg_duration_ms": 42.0,
                        "p50_duration_ms": 42.0,
                        "p95_duration_ms": 42.0,
                    }
                ]
            sa.event.remove(db.engine.sync_engine, "checkout", checkout)
            sa.event.remove(db.engine.sync_engine, "checkin", checkin)
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", execute)
            # A completed result must not conceal subsequent writes.
            await _insert_execution_metric(timestamp=datetime.now(timezone.utc), duration_ms=42)
            fresh = await authed_client.get("/api/v1/admin/usage/latency-stages")
            assert fresh.status_code == 200
            assert fresh.json()["stages"] == [
                {
                    "stage": "model",
                    "samples": 1,
                    "avg_duration_ms": 42.0,
                    "p50_duration_ms": 42.0,
                    "p95_duration_ms": 42.0,
                }
            ]
        assert db.engine.pool.checkedout() == 0
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for name, listener in [("checkout", checkout), ("checkin", checkin), ("before_cursor_execute", execute)]:
            if sa.event.contains(db.engine.sync_engine, name, listener):
                sa.event.remove(db.engine.sync_engine, name, listener)
        await db.close()


@pytest.mark.asyncio
async def test_latency_stages_deadline_cancels_real_postgres_lock_wait_and_returns_lease(
    authed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from framework.database.base import DatabaseConfig
    from framework.database.postgresql import PostgreSQLDatabase

    db = PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql", connection_string=os.environ["DATABASE_URL"], pool_size=2, max_overflow=0
        )
    )
    await db.initialize()
    assert db.engine is not None

    async def local_database():
        return db

    monkeypatch.setattr(usage_endpoint, "get_database", local_database)
    # The deadline is opt-in (USAGE_METRICS_DEADLINE_SECONDS).
    monkeypatch.setattr(usage_endpoint, "_USAGE_METRICS_DEADLINE_SECONDS", 0.05)
    try:
        async with db.async_session_factory() as blocker:
            await blocker.execute(sa.text("LOCK TABLE execution_metrics IN ACCESS EXCLUSIVE MODE"))
            response = await asyncio.wait_for(authed_client.get("/api/v1/admin/usage/latency-stages"), 3)
            assert response.status_code == 504
            assert response.json() == {"detail": "Usage reporting is taking too long. Please retry."}
            assert response.headers["Retry-After"] == "30"
            assert db.engine.pool.checkedout() == 1  # Only the owned blocker.
            await blocker.rollback()
        assert db.engine.pool.checkedout() == 0
        async with db.async_session_factory() as session:
            assert (await session.execute(sa.text("SELECT 42"))).scalar_one() == 42
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("callers", [1, 2])
async def test_shared_latency_stage_read_caller_cancellation_drains_only_the_last_owner(
    callers: int, authed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from framework.database.base import DatabaseConfig
    from framework.database.postgresql import PostgreSQLDatabase

    db = PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql", connection_string=os.environ["DATABASE_URL"], pool_size=2, max_overflow=0
        )
    )
    await db.initialize()
    assert db.engine is not None

    async def local_database():
        return db

    monkeypatch.setattr(usage_endpoint, "get_database", local_database)
    started = asyncio.Event()
    queries = 0

    def execute(_conn, _cursor, statement, _params, _context, _many):
        nonlocal queries
        if "WITH stage_rows" in statement:
            queries += 1
            started.set()

    tasks = []
    try:
        async with db.async_session_factory() as blocker:
            await blocker.execute(sa.text("LOCK TABLE execution_metrics IN ACCESS EXCLUSIVE MODE"))
            sa.event.listen(db.engine.sync_engine, "before_cursor_execute", execute)
            tasks = [
                asyncio.create_task(authed_client.get("/api/v1/admin/usage/latency-stages")) for _ in range(callers)
            ]
            await asyncio.wait_for(started.wait(), 5)
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            if callers == 1:
                assert db.engine.pool.checkedout() == 1
                assert not usage_endpoint._usage_stage_reads.get(db)
            else:
                assert not tasks[1].done()
            await blocker.rollback()
            if callers == 2:
                response = await asyncio.wait_for(tasks[1], 5)
                assert response.status_code == 200 and response.json()["stages"] == []
            assert queries == 1
        assert db.engine.pool.checkedout() == 0
        assert not usage_endpoint._usage_stage_reads.get(db)
        fresh = await authed_client.get("/api/v1/admin/usage/latency-stages")
        assert fresh.status_code == 200 and fresh.json()["stages"] == []
        assert queries == 2
    finally:
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if sa.event.contains(db.engine.sync_engine, "before_cursor_execute", execute):
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", execute)
        await db.close()
