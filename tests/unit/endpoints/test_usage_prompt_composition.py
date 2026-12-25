"""Prompt composition preserves the cost dashboard's signed admin gate and range contract."""

from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.endpoints import usage
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.mark.asyncio
async def test_prompt_composition_rejects_non_admin_and_invalid_ranges_before_reporting_reads(monkeypatch):
    app = FastAPI()
    app.include_router(usage.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(user_id="composition-reader", tenant_name="test")
    app.dependency_overrides[usage.resolve_scoped_budget_principal] = lambda: principal
    database = AsyncMock()
    monkeypatch.setattr(usage, "get_database", database)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/admin/usage/prompt-composition?range=7d")
        assert response.status_code == 403
        assert response.json() == {"detail": "Tenant admin permission required for prompt composition."}
        response = await client.get("/api/v1/admin/usage/prompt-composition?range=invalid")
        assert response.status_code == 422
    database.assert_not_awaited()
