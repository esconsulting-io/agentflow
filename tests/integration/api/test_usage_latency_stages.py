"""PostgreSQL-backed regressions for the usage latency-stage endpoint."""

from __future__ import annotations

from datetime import datetime, timezone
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
