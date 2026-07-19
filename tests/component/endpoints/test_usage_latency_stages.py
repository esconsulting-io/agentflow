from __future__ import annotations

from datetime import datetime, timezone
from typing import cast

import pytest
import sqlalchemy as sa

import app.endpoints.usage as usage_endpoint
from app.endpoints.usage import get_usage_latency_stages
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database import DatabaseInterface
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.component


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
        assert params == {"since": datetime(2026, 7, 13)}
        assert cast(datetime, params["since"]).tzinfo is None
        return _FakeRows()


class _FakeDatabase:
    def async_session_factory(self) -> _FakeSession:
        return _FakeSession()


@pytest.mark.asyncio
async def test_latency_stages_binds_naive_utc_and_preserves_utc_response(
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

    async def fake_get_database() -> DatabaseInterface:
        return cast(DatabaseInterface, _FakeDatabase())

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
