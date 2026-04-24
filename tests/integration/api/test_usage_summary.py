"""Integration tests for ``GET /api/v1/admin/usage/summary``.

Exercises the endpoint end-to-end against a real tenant Postgres:

- Aggregates ``llm_usage_events`` into totals + per-day/model/user/agent
  breakdowns with correct sums and ordering.
- Range filter honours the window lower bound and ``all`` returns every
  row.
- Empty-state returns zeros, not nulls.
- Tenant scoping: events attributed to a different tenant do not leak
  into the caller's rollup.
- Live budget counter surfaces through the ``budget`` block.

Requires a real ``DATABASE_URL`` — skipped when unset. Truncates
``llm_usage_events`` before + after each test for isolation and resets
the in-memory ``_tenant_spend`` counter around budget tests so spend
from sibling tests (or prior runs) can't pollute the assertion.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import os

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from framework.database.connection import get_database, set_current_tenant
from framework.llm import litellm_service
from framework.llm.litellm_service import _budget_key, get_tenant_spend, record_tenant_spend
from framework.middleware.auth0_middleware import Auth0User, get_current_user

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "syncly")
OTHER_TENANT = "other-tenant"


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _cleanup_events():
    """Truncate llm_usage_events around each test for isolation."""
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.commit()
    yield
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.commit()


@pytest.fixture(autouse=True)
async def _reset_tenant_spend():
    """Clear both budget backends so budget assertions are deterministic.

    The budget counter persists across tests in a single process: at
    module scope (``_tenant_spend`` dict) AND in Redis when ``REDIS_URL``
    is configured. ``record_tenant_spend`` writes through to Redis when
    available, so clearing only the in-memory dict leaves Redis keys
    behind and the next test sees stale spend from a sibling.
    """
    await _clear_budget_state()
    yield
    await _clear_budget_state()


async def _clear_budget_state() -> None:
    litellm_service._tenant_spend.clear()
    r = litellm_service._get_budget_redis()
    if r is not None:
        for tenant in (TENANT, OTHER_TENANT):
            with contextlib.suppress(Exception):
                await r.delete(_budget_key(tenant))


@pytest.fixture
def authed_client():
    """Client with Auth0 dependency overridden to ``TENANT``."""
    app.dependency_overrides[get_current_user] = lambda: Auth0User(
        auth0_user_id="auth0|test",
        email="admin@example.com",
        tenant_name=TENANT,
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def _insert_event(
    *,
    tenant: str = TENANT,
    user_id: str | None = "auth0|alice",
    principal_type: str = "human",
    agent_id: str | None = "agent_a",
    agent_name: str | None = "MainAgent",
    provider: str = "anthropic",
    model_name: str = "claude-opus-4-7",
    input_tokens: int = 100,
    output_tokens: int = 200,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    reasoning_tokens: int = 0,
    total_cost_usd: float = 0.5,
    input_cost_usd: float = 0.1,
    output_cost_usd: float = 0.4,
    success: bool = True,
    created_at: datetime | None = None,
) -> None:
    """Insert a single row into ``llm_usage_events`` with sensible defaults.

    Uses an explicit ``created_at`` when provided so range-filter tests
    can backdate rows. Writes through the current tenant DB session so
    the insert lands in the same database the endpoint will query.
    """
    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO llm_usage_events (
            created_at, tenant_name, user_id, principal_type,
            agent_id, agent_name, provider, model_name,
            input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens,
            input_cost_usd, output_cost_usd, total_cost_usd,
            pricing_version, success
        ) VALUES (
            COALESCE(:created_at, NOW()), :tenant_name, :user_id, :principal_type,
            :agent_id, :agent_name, :provider, :model_name,
            :input_tokens, :output_tokens, :cached_tokens, :cache_write_tokens, :reasoning_tokens,
            :input_cost_usd, :output_cost_usd, :total_cost_usd,
            :pricing_version, :success
        )
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sql,
            {
                "created_at": created_at,
                "tenant_name": tenant,
                "user_id": user_id,
                "principal_type": principal_type,
                "agent_id": agent_id,
                "agent_name": agent_name,
                "provider": provider,
                "model_name": model_name,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached_tokens": cached_tokens,
                "cache_write_tokens": cache_write_tokens,
                "reasoning_tokens": reasoning_tokens,
                "input_cost_usd": input_cost_usd,
                "output_cost_usd": output_cost_usd,
                "total_cost_usd": total_cost_usd,
                "pricing_version": "2026-04-23",
                "success": success,
            },
        )
        await session.commit()


@pytest.mark.asyncio
async def test_empty_state_returns_zero_totals_and_full_day_range(authed_client):
    """No events → zeros, empty breakdowns, full day range seeded."""
    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    body = r.json()
    assert body["range"] == "7d"

    totals = body["totals"]
    assert totals["cost_usd"] == 0.0
    assert totals["input_tokens"] == 0
    assert totals["output_tokens"] == 0
    assert totals["requests"] == 0
    assert totals["failed_requests"] == 0
    assert totals["total_tokens"] == 0

    budget = body["budget"]
    assert budget["limit_usd"] == 100.0
    assert budget["current_spend_usd"] == 0.0
    assert budget["remaining_usd"] == 100.0
    assert budget["percent_used"] == 0.0

    # Seven zero-rows covering today and the prior six days.
    assert len(body["by_day"]) == 7
    assert all(row["cost_usd"] == 0.0 and row["requests"] == 0 for row in body["by_day"])
    assert body["by_day"] == sorted(body["by_day"], key=lambda d: d["date"])
    assert body["by_model"] == []
    assert body["by_user"] == []
    assert body["by_agent"] == []


@pytest.mark.asyncio
async def test_all_range_has_empty_by_day_when_no_events(authed_client):
    """``range=all`` returns an empty day list when the table is empty."""
    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=all")

    assert r.status_code == 200
    assert r.json()["by_day"] == []


@pytest.mark.asyncio
async def test_aggregation_across_days_models_users_agents(authed_client):
    """10 events split across 3 days / 2 models / 2 users / 2 agents sum correctly."""
    now = datetime.now(timezone.utc)
    day0 = now
    day1 = now - timedelta(days=1)
    day2 = now - timedelta(days=2)

    # Day 0: 4 events — Alice/MainAgent on Opus + Bob/SubAgent on Sonnet.
    for _ in range(3):
        await _insert_event(
            created_at=day0,
            user_id="auth0|alice",
            agent_id="agent_main",
            agent_name="MainAgent",
            model_name="claude-opus-4-7",
            total_cost_usd=1.0,
            input_tokens=100,
            output_tokens=200,
        )
    await _insert_event(
        created_at=day0,
        user_id="auth0|bob",
        agent_id="agent_sub",
        agent_name="SubAgent",
        model_name="claude-sonnet-4-5",
        total_cost_usd=0.5,
        input_tokens=50,
        output_tokens=100,
    )

    # Day 1: 3 events — all Alice/MainAgent/Opus.
    for _ in range(3):
        await _insert_event(
            created_at=day1,
            user_id="auth0|alice",
            agent_id="agent_main",
            agent_name="MainAgent",
            model_name="claude-opus-4-7",
            total_cost_usd=1.0,
            input_tokens=100,
            output_tokens=200,
        )

    # Day 2: 3 events — Bob/SubAgent/Sonnet.
    for _ in range(3):
        await _insert_event(
            created_at=day2,
            user_id="auth0|bob",
            agent_id="agent_sub",
            agent_name="SubAgent",
            model_name="claude-sonnet-4-5",
            total_cost_usd=0.5,
            input_tokens=50,
            output_tokens=100,
        )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = r.json()
    assert r.status_code == 200
    totals = body["totals"]
    # 6 Opus events × $1 + 4 Sonnet events × $0.5 = $8.
    assert totals["cost_usd"] == pytest.approx(8.0)
    assert totals["requests"] == 10
    assert totals["failed_requests"] == 0
    # 6 Opus × 100 + 4 Sonnet × 50 = 800 input tokens.
    assert totals["input_tokens"] == 800
    assert totals["output_tokens"] == 1600

    # by_model is cost-descending.
    assert [(m["model"], m["requests"]) for m in body["by_model"]] == [
        ("claude-opus-4-7", 6),
        ("claude-sonnet-4-5", 4),
    ]
    assert body["by_model"][0]["cost_usd"] == pytest.approx(6.0)
    assert body["by_model"][1]["cost_usd"] == pytest.approx(2.0)

    # by_user is cost-descending; alice (6 × $1) beats bob (4 × $0.5).
    assert [(u["user_id"], u["requests"]) for u in body["by_user"]] == [
        ("auth0|alice", 6),
        ("auth0|bob", 4),
    ]

    # by_agent cost-descending.
    assert body["by_agent"][0]["agent_name"] == "MainAgent"
    assert body["by_agent"][0]["cost_usd"] == pytest.approx(6.0)
    assert body["by_agent"][1]["agent_name"] == "SubAgent"
    assert body["by_agent"][1]["cost_usd"] == pytest.approx(2.0)

    # by_day is ascending and the three populated days carry correct cost.
    by_day = {row["date"]: row for row in body["by_day"]}
    assert body["by_day"] == sorted(body["by_day"], key=lambda d: d["date"])
    assert by_day[day2.strftime("%Y-%m-%d")]["cost_usd"] == pytest.approx(1.5)
    assert by_day[day1.strftime("%Y-%m-%d")]["cost_usd"] == pytest.approx(3.0)
    assert by_day[day0.strftime("%Y-%m-%d")]["cost_usd"] == pytest.approx(3.5)


@pytest.mark.asyncio
async def test_range_filter_excludes_events_older_than_window(authed_client):
    """Old events fall outside ``7d`` but are included under ``all``."""
    now = datetime.now(timezone.utc)
    await _insert_event(created_at=now - timedelta(days=40), total_cost_usd=99.0)
    await _insert_event(created_at=now - timedelta(days=3), total_cost_usd=1.0)

    async with authed_client as client:
        r_7d = await client.get("/api/v1/admin/usage/summary?range=7d")
        r_all = await client.get("/api/v1/admin/usage/summary?range=all")

    assert r_7d.status_code == 200 and r_all.status_code == 200
    assert r_7d.json()["totals"]["requests"] == 1
    assert r_7d.json()["totals"]["cost_usd"] == pytest.approx(1.0)
    assert r_all.json()["totals"]["requests"] == 2
    assert r_all.json()["totals"]["cost_usd"] == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_tenant_isolation_excludes_other_tenants_events(authed_client):
    """Rows tagged with a different ``tenant_name`` must not appear in the rollup.

    Writes into the same per-tenant DB (the test fixture only spins one)
    but stamps ``tenant_name='other-tenant'`` — the endpoint's defensive
    ``WHERE tenant_name = :tenant`` filter must still exclude it.
    """
    await _insert_event(tenant=TENANT, total_cost_usd=1.0, user_id="auth0|alice")
    await _insert_event(tenant=OTHER_TENANT, total_cost_usd=99.0, user_id="auth0|mallory")

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = r.json()
    assert r.status_code == 200
    assert body["totals"]["requests"] == 1
    assert body["totals"]["cost_usd"] == pytest.approx(1.0)
    user_ids = {u["user_id"] for u in body["by_user"]}
    assert user_ids == {"auth0|alice"}


@pytest.mark.asyncio
async def test_budget_reflects_live_tenant_spend(authed_client):
    """``record_tenant_spend`` → ``budget.current_spend_usd`` matches."""
    await record_tenant_spend(TENANT, 23.45)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    budget = r.json()["budget"]
    assert r.status_code == 200
    assert budget["limit_usd"] == 100.0
    assert budget["current_spend_usd"] == pytest.approx(23.45)
    assert budget["remaining_usd"] == pytest.approx(76.55)
    assert budget["percent_used"] == pytest.approx(23.45)


@pytest.mark.asyncio
async def test_budget_scoped_to_caller_tenant_not_cross_tenant(authed_client):
    """Spend recorded for another tenant must not leak into the caller's budget."""
    await record_tenant_spend(OTHER_TENANT, 99.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    assert r.json()["budget"]["current_spend_usd"] == 0.0
    # Sanity-check the sibling key was actually written. Routes through
    # get_tenant_spend so the assertion holds regardless of whether
    # record_tenant_spend wrote to Redis (CI) or the in-memory dict.
    assert await get_tenant_spend(OTHER_TENANT) == pytest.approx(99.0)


@pytest.mark.asyncio
async def test_budget_reflects_per_tenant_override_not_env_default(authed_client):
    """Setting a per-tenant cap via /admin/budget must surface in the dashboard."""
    from framework.services.tenant_config_service import (
        invalidate_tenant_cache,
        set_tenant_monthly_budget,
    )

    await set_tenant_monthly_budget(250.0, updated_by="auth0|test")
    invalidate_tenant_cache()  # belt-and-braces; set_* already busts
    try:
        await record_tenant_spend(TENANT, 50.0)

        async with authed_client as client:
            r = await client.get("/api/v1/admin/usage/summary?range=7d")

        budget = r.json()["budget"]
        assert r.status_code == 200
        assert budget["limit_usd"] == 250.0  # per-tenant override, not env default 100.0
        assert budget["current_spend_usd"] == pytest.approx(50.0)
        assert budget["remaining_usd"] == pytest.approx(200.0)
        assert budget["percent_used"] == pytest.approx(20.0)
    finally:
        # Always clear the override so sibling tests (e.g. empty-state) that
        # assert ``limit_usd == 100.0`` don't fail with a confusing leak when
        # one of the above assertions throws.
        await set_tenant_monthly_budget(None, updated_by="auth0|test")


@pytest.mark.asyncio
async def test_failed_requests_counted_but_cost_still_rolls_into_total(authed_client):
    """``success=false`` rows bump ``failed_requests`` and still contribute cost."""
    await _insert_event(success=True, total_cost_usd=1.0)
    await _insert_event(success=False, total_cost_usd=0.25)
    await _insert_event(success=False, total_cost_usd=0.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    totals = r.json()["totals"]
    assert r.status_code == 200
    assert totals["requests"] == 3
    assert totals["failed_requests"] == 2
    assert totals["cost_usd"] == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_total_tokens_does_not_double_count_cached_or_reasoning(authed_client):
    """``total_tokens`` is ``input + output``; cached/reasoning are subsets, not addends."""
    # input_tokens carries the prompt-cache subsets; output_tokens carries reasoning.
    await _insert_event(
        input_tokens=1000,
        output_tokens=500,
        cached_tokens=400,  # subset of input_tokens
        cache_write_tokens=100,  # subset of input_tokens
        reasoning_tokens=200,  # subset of output_tokens
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    totals = r.json()["totals"]
    assert r.status_code == 200
    assert totals["input_tokens"] == 1000
    assert totals["output_tokens"] == 500
    assert totals["cached_tokens"] == 400
    assert totals["cache_write_tokens"] == 100
    assert totals["reasoning_tokens"] == 200
    # 1000 + 500 = 1500, NOT 1000 + 500 + 400 + 100 + 200 = 2200.
    assert totals["total_tokens"] == 1500
