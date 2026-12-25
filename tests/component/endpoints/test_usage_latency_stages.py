from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import cast

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

import agentflow_core.app.endpoints.usage as usage_endpoint
from agentflow_core.app.endpoints.usage import get_usage_latency_stages
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database import PostgreSQLSessionPool
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


class _FakeRows:
    def mappings(self) -> _FakeRows:
        return self

    def all(self) -> list[dict[str, object]]:
        return [
            {
                "stage": "model",
                "samples": 2,
                "avg_duration_ms": 125.0,
                "p50_duration_ms": 120.0,
                "p95_duration_ms": 148.0,
            }
        ]


class _FakeSession:
    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, _statement: sa.TextClause, params: dict[str, object]) -> _FakeRows:
        assert params == {"since": datetime(2026, 7, 13, tzinfo=timezone.utc)}
        assert cast(datetime, params["since"]).tzinfo is timezone.utc
        return _FakeRows()


class _FakeDatabase:
    def async_session_factory(self) -> _FakeSession:
        return _FakeSession()


@pytest.mark.asyncio
async def test_latency_stages_binds_aware_utc_and_preserves_utc_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frozen_now = datetime(2026, 7, 19, 12, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen_now.replace(tzinfo=None)
            return frozen_now.astimezone(tz)

    async def allow_admin(_current_user: AuthenticatedPrincipal, *, detail: str) -> None:
        assert detail == "Tenant admin permission required for usage metrics."

    async def fake_get_database() -> PostgreSQLSessionPool:
        return cast(PostgreSQLSessionPool, _FakeDatabase())

    monkeypatch.setattr(usage_endpoint, "datetime", FixedDateTime)
    monkeypatch.setattr(usage_endpoint, "require_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(usage_endpoint, "get_database", fake_get_database)

    response = await get_usage_latency_stages(
        range_="7d",
        current_user=authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|admin"),
            email="admin@example.com",
            tenant_name="tenant",
        ),
    )

    assert response.model_dump() == {
        "range": "7d",
        "since": "2026-07-13T00:00:00Z",
        "stages": [
            {
                "stage": "model",
                "samples": 2,
                "avg_duration_ms": 125.0,
                "p50_duration_ms": 120.0,
                "p95_duration_ms": 148.0,
            }
        ],
    }


@pytest.mark.asyncio
async def test_latency_stages_preserves_query_error_contract_when_session_acquisition_fails(monkeypatch) -> None:
    class FailedSession(_FakeSession):
        async def __aenter__(self):
            raise sa.exc.SQLAlchemyError("Session acquisition unavailable")

    class FailedDatabase(_FakeDatabase):
        def async_session_factory(self):
            return FailedSession()

    database = FailedDatabase()

    async def allow_admin(_current_user, *, detail):
        pass

    async def get_database():
        return database

    monkeypatch.setattr(usage_endpoint, "require_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(usage_endpoint, "get_database", get_database)
    with pytest.raises(HTTPException) as error:
        await get_usage_latency_stages(
            range_="7d",
            current_user=authenticated_principal_fixture(
                user_id=canonical_test_user_id("auth0|admin"), email="admin@example.com", tenant_name="tenant"
            ),
        )
    assert error.value.status_code == 500
    assert error.value.detail == "Failed to load usage latency stages"
    assert isinstance(error.value.__cause__, sa.exc.SQLAlchemyError)
    assert not usage_endpoint._stage_reads.by_db.get(database)


@pytest.mark.asyncio
async def test_latency_stages_keeps_retryable_database_busy_response_for_shared_callers(monkeypatch) -> None:
    from agentflow_core.app.asgi import database_busy_error_handler

    class BusySession(_FakeSession):
        async def __aenter__(self):
            await asyncio.sleep(0.05)  # let the concurrent callers join the shared read
            raise DatabaseBusyError(scope="tenant", retry_after_seconds=1)

    class BusyDatabase(_FakeDatabase):
        def async_session_factory(self):
            return BusySession()

    database = BusyDatabase()

    def admin() -> AuthenticatedPrincipal:
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|admin"), email="admin@example.com", tenant_name="tenant"
        )

    async def allow_admin(_current_user, *, detail):
        pass

    async def get_database():
        return database

    monkeypatch.setattr(usage_endpoint, "require_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(usage_endpoint, "get_database", get_database)
    with pytest.raises(DatabaseBusyError):
        await get_usage_latency_stages(range_="7d", current_user=admin())
    assert not usage_endpoint._stage_reads.by_db.get(database)

    app = FastAPI()
    app.include_router(usage_endpoint.router, prefix="/api/v1")
    app.add_exception_handler(DatabaseBusyError, database_busy_error_handler)
    app.dependency_overrides[get_current_user] = admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = await asyncio.gather(*(client.get("/api/v1/admin/usage/latency-stages?range=7d") for _ in range(3)))
    assert [response.status_code for response in responses] == [503, 503, 503]
    for response in responses:
        assert response.headers["Retry-After"] == "1"
        body = response.json()
        assert body["error"] == "database_busy"
        assert body["retryable"] is True
        assert body["scope"] == "tenant"
    assert not usage_endpoint._stage_reads.by_db.get(database)
