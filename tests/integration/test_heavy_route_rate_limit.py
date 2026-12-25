"""A burst from one verified principal leaves another principal's tenant capacity available."""

import asyncio
import os
from uuid import uuid4

from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient
import pytest
from redis.asyncio import Redis

from agentflow_core.app.middleware import rate_limit
from agentflow_core.app.middleware.auth import claims as auth_claims
from tests.fixtures.prerequisites import require_env
from tests.fixtures.signed_tokens import legacy_auth0  # noqa: F401 - pytest fixture


@pytest.mark.integration
async def test_principal_burst_preserves_shared_tenant_capacity(monkeypatch, legacy_auth0):  # noqa: F811
    url = os.getenv("BUDGET_TEST_REDIS_URL") or require_env(
        "REDIS_URL", "route rate limits are enforced in a real Redis"
    )
    tenant = f"quota-{uuid4().hex}"
    redis = Redis.from_url(url)

    async def redis_client():
        return redis

    def user_token(subject):
        return legacy_auth0.token({"sub": subject, f"{auth_claims.CLAIM_KEY_PREFIX}tenant": tenant})

    monkeypatch.setattr(rate_limit, "get_shared_redis", redis_client)
    monkeypatch.setattr(rate_limit, "HEAVY_ROUTE_PRINCIPAL_RPM", 2)
    app = FastAPI()
    app.add_middleware(rate_limit.HeavyRouteRateLimitMiddleware, routes=app.routes, limit_per_minute=3)

    @app.post("/api/v1/batches", status_code=204, openapi_extra={"x-agentflow-heavy-route": True})
    async def admitted():
        return Response(status_code=204)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            async def request(subject):
                return await client.post("/api/v1/batches", headers={"Authorization": f"Bearer {user_token(subject)}"})

            burst = await asyncio.gather(*(request("first") for _ in range(6)))
            assert sorted(response.status_code for response in burst) == [204, 204, 429, 429, 429, 429]
            assert all(
                response.json()["details"]["limit_per_minute"] == 2 for response in burst if response.status_code == 429
            )
            assert (await request("second")).status_code == 204
            exhausted = await request("third")
            assert exhausted.status_code == 429
            assert exhausted.json()["details"]["limit_per_minute"] == 3
    finally:
        await redis.aclose()
