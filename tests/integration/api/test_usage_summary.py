"""Integration tests for ``GET /api/v1/admin/usage/summary``.

Exercises the endpoint end-to-end against a real tenant Postgres:

- Aggregates ``llm_usage_events`` into totals + per-day/model/user/agent
  breakdowns with correct sums and ordering.
- Range filter honours the window lower bound and ``all`` returns every
  row.
- Empty-state returns zeros, not nulls.
- Tenant scoping: events attributed to a different tenant do not leak
  into the caller's rollup.
- Live budget counters and durable usage rows both feed displayed spend; drift diagnostics expose mismatches.

Requires a real ``DATABASE_URL`` and an explicit disposable ``TENANT``. Clears
usage source tables before + after each test for isolation and resets the live
budget counters so spend from sibling tests (or prior runs) can't pollute the
assertion.
"""

from __future__ import annotations

import contextlib
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import os
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.connection import get_database, set_current_tenant
from framework.llm import litellm_service
from framework.llm.litellm_service import (
    _budget_key,
    _user_budget_key,
    get_tenant_spend,
    record_tenant_spend,
    record_user_spend,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
    pytest.mark.skipif(
        not os.getenv("TENANT"),
        reason="Explicit disposable TENANT required because usage source tables are cleared",
    ),
    pytest.mark.skipif(
        os.getenv("TENANT", "").lower() == "syncly" and os.getenv("ALLOW_USAGE_SUMMARY_TESTS_ON_SYNCLY") != "1",
        reason="Refusing to clear usage tables in TENANT=syncly without ALLOW_USAGE_SUMMARY_TESTS_ON_SYNCLY=1",
    ),
]

TENANT = os.getenv("TENANT", "")
OTHER_TENANT = "other-tenant"


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _cleanup_usage_sources():
    """Remove usage-dashboard source rows around each test for isolation.

    The endpoint intentionally reads all legacy ``execution_metrics`` rows in a
    tenant DB, so these tests must run against a disposable tenant database.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.execute(sa.text("DELETE FROM conversations WHERE id LIKE 'usage_conv_%'"))
        await session.execute(sa.text("DELETE FROM agents WHERE id LIKE 'usage_agent_%'"))
        await session.execute(sa.text("DELETE FROM user_budget_config"))
        await session.commit()
    yield
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.execute(sa.text("DELETE FROM conversations WHERE id LIKE 'usage_conv_%'"))
        await session.execute(sa.text("DELETE FROM agents WHERE id LIKE 'usage_agent_%'"))
        await session.execute(sa.text("DELETE FROM user_budget_config"))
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
            with contextlib.suppress(Exception):
                await r.delete(_user_budget_key(tenant, "auth0|alice"))


@pytest.fixture
def authed_client():
    """Client with Auth0 dependency overridden to ``TENANT``.

    See test_brand_profile_endpoints.py admin_client for the dev-bypass rationale.
    """
    app.dependency_overrides[get_current_user] = lambda: Auth0User(
        auth0_user_id="dev|local-dev-user",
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
def non_admin_client():
    """Client with a non-admin user override."""
    app.dependency_overrides[get_current_user] = lambda: Auth0User(
        auth0_user_id="auth0|viewer",
        email="viewer@example.com",
        tenant_name=TENANT,
        token_scopes=[],
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_usage_summary_rejects_non_admin_users(non_admin_client):
    async with non_admin_client as client:
        resp = await client.get("/api/v1/admin/usage/summary")

    assert resp.status_code == 403, resp.text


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
    conversation_id: str | None = None,
    metadata: dict[str, object] | None = None,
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
            agent_id, agent_name, conversation_id, provider, model_name,
            input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens,
            input_cost_usd, output_cost_usd, total_cost_usd,
            pricing_version, success, metadata
        ) VALUES (
            COALESCE(:created_at, NOW()), :tenant_name, :user_id, :principal_type,
            :agent_id, :agent_name, :conversation_id, :provider, :model_name,
            :input_tokens, :output_tokens, :cached_tokens, :cache_write_tokens, :reasoning_tokens,
            :input_cost_usd, :output_cost_usd, :total_cost_usd,
            :pricing_version, :success, CAST(:metadata AS JSONB)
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
                "conversation_id": conversation_id,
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
                "metadata": json.dumps(metadata or {}),
            },
        )
        await session.commit()


async def _insert_agent_conversation(
    *,
    agent_id: str,
    agent_name: str,
    conversation_id: str,
    user_id: str | None = "auth0|alice",
) -> None:
    db = await get_database()
    agent_sql = sa.text(
        """
        INSERT INTO agents (id, name, is_system_agent, is_active)
        VALUES (:agent_id, :agent_name, false, true)
        ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name
        """
    )
    conversation_sql = sa.text(
        """
        INSERT INTO conversations (id, owner_user_id, title, agent_id, is_active)
        VALUES (:conversation_id, :user_id, 'Usage summary test', :agent_id, true)
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(agent_sql, {"agent_id": agent_id, "agent_name": agent_name})
        await session.execute(
            conversation_sql,
            {"conversation_id": conversation_id, "user_id": user_id, "agent_id": agent_id},
        )
        await session.commit()


async def _insert_legacy_metric(
    *,
    user_id: str | None = "auth0|alice",
    principal_type: str | None = None,
    agent_id: str = "usage_agent_main",
    agent_name: str = "Usage Test MainAgent",
    model_name: str = "claude-opus-4-7",
    input_tokens: int = 100,
    output_tokens: int = 200,
    total_cost_usd: float = 0.5,
    success: bool = True,
    timestamp: datetime | None = None,
    orphaned: bool = False,
) -> None:
    """Insert pre-``llm_usage_events`` usage as a legacy execution metric.

    ``orphaned=True`` leaves ``conversation_id`` NULL — the state after the
    owning conversation is deleted (FK ``ondelete=SET NULL``) — so the rollup's
    left join to ``conversations`` must still count the spend.
    """
    db = await get_database()
    created_at = (timestamp or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
    conversation_id = None if orphaned else f"usage_conv_{uuid.uuid4().hex[:12]}"
    if conversation_id is not None:
        await _insert_agent_conversation(
            agent_id=agent_id,
            agent_name=agent_name,
            conversation_id=conversation_id,
            user_id=user_id,
        )
    metric_sql = sa.text(
        """
        INSERT INTO execution_metrics (
            id, call_id, conversation_id, execution_type,
            total_tokens, input_tokens, output_tokens, total_cost, llm_calls,
            models_used, success, custom_metrics, timestamp
        ) VALUES (
            :metric_id, :call_id, :conversation_id, 'agent',
            :total_tokens, :input_tokens, :output_tokens, :total_cost, 1,
            CAST(:models_used AS JSON), :success, CAST(:custom_metrics AS JSON), :timestamp
        )
        """
    )
    custom_metrics = {"primary_model": model_name}
    if principal_type is not None:
        custom_metrics["principal_type"] = principal_type

    values = {
        "agent_id": agent_id,
        "agent_name": agent_name,
        "conversation_id": conversation_id,
        "user_id": user_id,
        "metric_id": f"usage_metric_{uuid.uuid4().hex[:12]}",
        "call_id": f"usage_call_{uuid.uuid4().hex[:12]}",
        "total_tokens": input_tokens + output_tokens,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_cost": total_cost_usd,
        "models_used": json.dumps([model_name]),
        "custom_metrics": json.dumps(custom_metrics),
        "success": success,
        "timestamp": created_at,
    }
    async with db.async_session_factory() as session:
        await session.execute(metric_sql, values)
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
    assert body["by_day_model"] == []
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
async def test_usage_user_breakdown_returns_empty_state_for_user_without_events(authed_client):
    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/user-breakdown?range=7d&user_id=auth0%7Cmissing")

    assert r.status_code == 200
    body = r.json()
    assert body["range"] == "7d"
    assert body["user_id"] == "auth0|missing"
    assert body["totals"]["cost_usd"] == pytest.approx(0.0)
    assert body["totals"]["requests"] == 0
    assert body["totals"]["total_tokens"] == 0
    assert body["by_model"] == []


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

    by_day_model = {(row["date"], row["model"]): row for row in body["by_day_model"]}
    assert by_day_model[(day2.strftime("%Y-%m-%d"), "claude-sonnet-4-5")]["cost_usd"] == pytest.approx(1.5)
    assert by_day_model[(day1.strftime("%Y-%m-%d"), "claude-opus-4-7")]["cost_usd"] == pytest.approx(2.0)
    assert by_day_model[(day1.strftime("%Y-%m-%d"), "claude-sonnet-4-5")]["cost_usd"] == pytest.approx(1.0)
    assert by_day_model[(day0.strftime("%Y-%m-%d"), "claude-opus-4-7")]["cost_usd"] == pytest.approx(3.5)


@pytest.mark.asyncio
async def test_summary_by_day_model_excludes_embedding_rows(authed_client):
    await _insert_event(provider="openai", model_name="gpt-5.5", total_cost_usd=1.0)
    await _insert_event(
        provider="openai",
        model_name="text-embedding-3-small",
        total_cost_usd=0.2,
        metadata={"operation": "embedding"},
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = r.json()
    assert r.status_code == 200
    assert body["totals"]["cost_usd"] == pytest.approx(1.2)
    assert body["totals"]["embedding_requests"] == 1
    assert body["totals"]["embedding_cost_usd"] == pytest.approx(0.2)
    assert [(row["model"], row["cost_usd"]) for row in body["by_day_model"]] == [("gpt-5.5", pytest.approx(1.0))]


@pytest.mark.asyncio
async def test_usage_summary_by_agent_uses_conversation_agent(authed_client):
    main_agent_id = "usage_agent_main"
    snowflake_agent_id = "usage_agent_snowflake"
    conversation_id = "usage_conv_snowflake"

    await _insert_agent_conversation(
        agent_id=snowflake_agent_id,
        agent_name="SnowflakeAgent",
        conversation_id=conversation_id,
    )
    await _insert_event(
        agent_id=main_agent_id,
        agent_name="MainAgent",
        conversation_id=conversation_id,
        total_cost_usd=1.5,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    by_agent = {row["agent_id"]: row for row in r.json()["by_agent"]}
    assert snowflake_agent_id in by_agent
    assert main_agent_id not in by_agent
    assert by_agent[snowflake_agent_id]["agent_name"] == "SnowflakeAgent"
    assert by_agent[snowflake_agent_id]["requests"] == 1
    assert by_agent[snowflake_agent_id]["cost_usd"] == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_by_agent_merges_name_only_rows_with_matching_agent_case_insensitively(authed_client):
    """Rows that resolved only an agent name land in the bar of the same-named agent.

    The recorder sometimes captures ``agent_name`` (contextvar) without an
    ``agent_id`` or conversation linkage; when an agent with that name
    exists, those rows must not form a second bar. Agent names are unique
    under ``lower(name)``, so casing differences in persisted usage rows
    still resolve to the canonical agent. Names with no matching agent keep
    grouping by name.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO agents (id, name, is_system_agent, is_active)
                VALUES ('usage_agent_main', 'Usage Test MainAgent', false, true)
                """
            )
        )
        await session.commit()

    await _insert_event(agent_id="usage_agent_main", agent_name="Usage Test MainAgent", total_cost_usd=2.0)
    await _insert_event(agent_id=None, agent_name="Usage Test MainAgent", total_cost_usd=1.0)
    await _insert_event(agent_id=None, agent_name="usage test mainagent", total_cost_usd=0.5)
    await _insert_event(agent_id=None, agent_name="Usage Test OrphanAgent", total_cost_usd=0.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    by_agent = r.json()["by_agent"]
    assert [(a["agent_id"], a["agent_name"], a["requests"]) for a in by_agent] == [
        ("usage_agent_main", "Usage Test MainAgent", 3),
        (None, "Usage Test OrphanAgent", 1),
    ]
    assert by_agent[0]["cost_usd"] == pytest.approx(3.5)
    assert by_agent[1]["cost_usd"] == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_embedding_rows_excluded_from_by_agent_but_counted_in_totals(authed_client):
    """Embedding calls are provider spend, not agent-run spend.

    They must stay in totals, by-day, and by-model so the page matches the
    provider bill, but drop out of the by-agent breakdown.
    """
    await _insert_event(agent_id="agent_main", agent_name="MainAgent", total_cost_usd=1.0)
    await _insert_event(
        agent_id="agent_main",
        agent_name="MainAgent",
        provider="openai",
        model_name="text-embedding-3-small",
        total_cost_usd=0.5,
        metadata={"operation": "embedding"},
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = r.json()
    assert r.status_code == 200
    assert body["totals"]["cost_usd"] == pytest.approx(1.5)
    assert body["totals"]["requests"] == 2
    assert body["totals"]["embedding_requests"] == 1
    assert body["totals"]["embedding_cost_usd"] == pytest.approx(0.5)
    assert sum(d["cost_usd"] for d in body["by_day"]) == pytest.approx(1.5)
    assert {(m["model"], m["requests"]) for m in body["by_model"]} == {
        ("claude-opus-4-7", 1),
        ("text-embedding-3-small", 1),
    }
    assert [(a["agent_id"], a["requests"]) for a in body["by_agent"]] == [("agent_main", 1)]
    assert body["by_agent"][0]["cost_usd"] == pytest.approx(1.0)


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
async def test_budget_reports_live_counter_with_recorded_spend_as_drift(authed_client):
    """The Cost dashboard headline preserves live-counter spend while exposing durable recorded drift."""
    await record_tenant_spend(TENANT, 23.45)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    budget = r.json()["budget"]
    assert r.status_code == 200
    assert budget["limit_usd"] == 100.0
    assert budget["current_spend_usd"] == pytest.approx(23.45)
    assert budget["recorded_monthly_cost_usd"] == pytest.approx(0.0)
    assert budget["live_enforcement_counter_usd"] == pytest.approx(23.45)
    assert budget["live_spend_usd"] == pytest.approx(23.45)
    assert budget["durable_spend_usd"] == pytest.approx(0.0)
    assert budget["spend_source"] == "live"
    assert budget["spend_drift_usd"] == pytest.approx(23.45)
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
        await _insert_event(total_cost_usd=50.0)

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
async def test_by_user_preserves_live_monthly_spend_with_recorded_cost_drift(authed_client):
    """Per-user cost rows keep live spend semantics while exposing recorded cost drift."""
    from framework.services.user_budget_service import set_user_monthly_budget

    await set_user_monthly_budget("auth0|alice", 12.5, updated_by="auth0|admin")
    await record_user_spend(TENANT, "auth0|alice", 3.0)
    await _insert_event(user_id="auth0|alice", principal_type="human", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    alice = r.json()["by_user"][0]
    assert alice["user_id"] == "auth0|alice"
    assert alice["monthly_budget_usd"] == pytest.approx(12.5)
    assert alice["effective_monthly_budget_usd"] == pytest.approx(12.5)
    assert alice["monthly_spend_usd"] == pytest.approx(3.0)
    assert alice["recorded_monthly_cost_usd"] == pytest.approx(1.25)
    assert alice["live_enforcement_counter_usd"] == pytest.approx(3.0)
    assert alice["live_monthly_spend_usd"] == pytest.approx(3.0)
    assert alice["durable_monthly_spend_usd"] == pytest.approx(1.25)
    assert alice["monthly_spend_source"] == "live"
    assert alice["monthly_spend_drift_usd"] == pytest.approx(1.75)
    assert alice["monthly_enforcement_drift_usd"] == pytest.approx(1.75)
    assert alice["monthly_remaining_usd"] == pytest.approx(9.5)
    assert alice["monthly_percent_used"] == pytest.approx(24.0)


@pytest.mark.asyncio
async def test_by_user_clamps_effective_cap_to_tenant_budget(authed_client):
    """User rows display the binding cap when the tenant budget is lower."""
    from framework.services.tenant_config_service import set_tenant_monthly_budget
    from framework.services.user_budget_service import set_user_monthly_budget

    await set_tenant_monthly_budget(10.0, updated_by="auth0|admin")
    await set_user_monthly_budget("auth0|alice", 12.5, updated_by="auth0|admin")
    await record_user_spend(TENANT, "auth0|alice", 3.0)
    await _insert_event(user_id="auth0|alice", principal_type="human", total_cost_usd=1.25)

    try:
        async with authed_client as client:
            r = await client.get("/api/v1/admin/usage/summary?range=7d")

        assert r.status_code == 200
        alice = r.json()["by_user"][0]
        assert alice["monthly_budget_usd"] == pytest.approx(12.5)
        assert alice["effective_monthly_budget_usd"] == pytest.approx(10.0)
        assert alice["monthly_remaining_usd"] == pytest.approx(7.0)
        assert alice["monthly_percent_used"] == pytest.approx(30.0)
    finally:
        await set_tenant_monthly_budget(None, updated_by="auth0|admin")


@pytest.mark.asyncio
async def test_by_user_zero_default_budget_returns_zero_remaining_and_percent(authed_client, monkeypatch):
    """A configured zero default is still a known cap, not an unattributed user."""
    import app.endpoints.usage as usage_endpoint

    monkeypatch.setattr(usage_endpoint, "LLM_BUDGET_PER_USER", 0.0)
    await record_user_spend(TENANT, "auth0|alice", 3.0)
    await _insert_event(user_id="auth0|alice", principal_type="human", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    alice = r.json()["by_user"][0]
    assert alice["effective_monthly_budget_usd"] == pytest.approx(0.0)
    assert alice["monthly_remaining_usd"] == pytest.approx(0.0)
    assert alice["monthly_percent_used"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_by_user_blank_user_id_does_not_load_budget_override(authed_client):
    """Malformed blank attribution should not turn the summary endpoint into a 500."""
    await _insert_event(user_id="   ", principal_type="human", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    row = r.json()["by_user"][0]
    assert row["user_id"] is None
    assert row["effective_monthly_budget_usd"] is None
    assert row["monthly_spend_usd"] == pytest.approx(0.0)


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


@pytest.mark.asyncio
async def test_legacy_execution_metrics_feed_summary_when_usage_events_are_empty(authed_client):
    """Existing execution metrics should keep the dashboard from showing false zeroes."""
    now = datetime.now(timezone.utc)
    await _insert_legacy_metric(
        timestamp=now,
        user_id="auth0|alice",
        agent_id="usage_agent_main",
        agent_name="Usage Test MainAgent",
        model_name="claude-opus-4-7",
        input_tokens=100,
        output_tokens=200,
        total_cost_usd=1.25,
    )
    await _insert_legacy_metric(
        timestamp=now - timedelta(days=1),
        user_id="auth0|bob",
        agent_id="usage_agent_sub",
        agent_name="Usage Test SubAgent",
        model_name="claude-sonnet-4-5",
        input_tokens=50,
        output_tokens=80,
        total_cost_usd=0.75,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = r.json()
    assert r.status_code == 200
    assert body["totals"]["cost_usd"] == pytest.approx(2.0)
    assert body["totals"]["input_tokens"] == 150
    assert body["totals"]["output_tokens"] == 280
    assert body["totals"]["requests"] == 2

    assert [(m["model"], m["cost_usd"]) for m in body["by_model"]] == [
        ("claude-opus-4-7", pytest.approx(1.25)),
        ("claude-sonnet-4-5", pytest.approx(0.75)),
    ]
    assert [(u["user_id"], u["monthly_spend_usd"]) for u in body["by_user"]] == [
        ("auth0|alice", pytest.approx(1.25)),
        ("auth0|bob", pytest.approx(0.75)),
    ]
    assert [a["agent_name"] for a in body["by_agent"]] == ["Usage Test MainAgent", "Usage Test SubAgent"]
    assert body["budget"]["current_spend_usd"] == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_orphaned_legacy_metric_still_counts_after_conversation_delete(authed_client):
    """A metric whose conversation was deleted (conversation_id NULL) still rolls into totals.

    Deleting a conversation nulls ``execution_metrics.conversation_id`` instead
    of cascading the row away; the rollup left-joins conversations so the
    surviving spend keeps counting (an inner join would have dropped it).
    """
    await _insert_legacy_metric(
        orphaned=True,
        input_tokens=100,
        output_tokens=200,
        total_cost_usd=1.25,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    body = r.json()
    assert body["totals"]["cost_usd"] == pytest.approx(1.25)
    assert body["totals"]["input_tokens"] == 100
    assert body["totals"]["output_tokens"] == 200
    assert body["totals"]["requests"] == 1
    # No owning conversation → unattributed agent, but the cost still counts.
    assert body["by_agent"] == [{"agent_id": None, "agent_name": None, "cost_usd": pytest.approx(1.25), "requests": 1}]


@pytest.mark.asyncio
async def test_legacy_execution_metrics_preserve_principal_type_metadata(authed_client):
    await _insert_legacy_metric(
        user_id="svc|robot",
        principal_type="machine",
        total_cost_usd=1.25,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    body = r.json()
    assert [(row["user_id"], row["principal_type"]) for row in body["by_user"]] == [("svc|robot", "service")]


@pytest.mark.asyncio
async def test_new_usage_events_cut_off_legacy_metrics_to_avoid_double_counting(authed_client):
    """Once event rows exist in a range, later legacy metrics are not added on top."""
    now = datetime.now(timezone.utc)
    await _insert_legacy_metric(timestamp=now - timedelta(days=2), total_cost_usd=2.0)
    await _insert_event(created_at=now - timedelta(days=1), total_cost_usd=3.0)
    await _insert_legacy_metric(timestamp=now, total_cost_usd=99.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    totals = r.json()["totals"]
    assert totals["requests"] == 2
    assert totals["cost_usd"] == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_legacy_cutoff_uses_global_first_usage_event_not_selected_range(authed_client):
    now = datetime.now(timezone.utc)
    await _insert_event(created_at=now - timedelta(days=45), total_cost_usd=3.0)
    await _insert_legacy_metric(timestamp=now - timedelta(days=1), total_cost_usd=99.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    totals = r.json()["totals"]
    assert totals["requests"] == 0
    assert totals["cost_usd"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_usage_events_endpoint_returns_paginated_durable_events(authed_client):
    await _insert_event(user_id="auth0|alice", model_name="claude-opus-4-7", total_cost_usd=1.25)
    await _insert_event(user_id="auth0|bob", model_name="claude-sonnet-4-5", total_cost_usd=0.75)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/events?range=7d&limit=1&offset=0")

    body = r.json()
    assert r.status_code == 200
    assert body["total"] == 2
    assert body["limit"] == 1
    assert len(body["events"]) == 1
    assert body["events"][0]["pricing_version"] == "2026-04-23"


@pytest.mark.asyncio
async def test_usage_user_breakdown_aggregates_selected_user_by_model(authed_client):
    now = datetime.now(timezone.utc)
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id="auth0|alice",
        provider="openai",
        model_name="gpt-5.5",
        input_tokens=100,
        output_tokens=50,
        total_cost_usd=1.25,
    )
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id="auth0|alice",
        provider="anthropic",
        model_name="claude-sonnet-4-5",
        input_tokens=200,
        output_tokens=75,
        total_cost_usd=2.0,
    )
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id="auth0|bob",
        provider="openai",
        model_name="gpt-5.5",
        total_cost_usd=99.0,
    )
    await _insert_event(
        created_at=now - timedelta(days=40),
        user_id="auth0|alice",
        provider="xai",
        model_name="grok-4",
        total_cost_usd=50.0,
    )

    async with authed_client as client:
        r = await client.get(
            "/api/v1/admin/usage/user-breakdown",
            params={"range": "7d", "user_id": "auth0|alice"},
        )

    body = r.json()
    assert r.status_code == 200
    assert body["user_id"] == "auth0|alice"
    assert body["totals"]["cost_usd"] == pytest.approx(3.25)
    assert body["totals"]["requests"] == 2
    assert body["totals"]["input_tokens"] == 300
    assert body["totals"]["output_tokens"] == 125
    assert [(row["provider"], row["model"], row["cost_usd"]) for row in body["by_model"]] == [
        ("anthropic", "claude-sonnet-4-5", pytest.approx(2.0)),
        ("openai", "gpt-5.5", pytest.approx(1.25)),
    ]


@pytest.mark.asyncio
async def test_usage_events_csv_export(authed_client):
    await _insert_event(user_id="auth0|alice", model_name="claude-opus-4-7", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/events.csv?range=7d")

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "model_name" in r.text
    assert "total_cost_usd" in r.text
    assert "pricing_basis" in r.text
    assert "metadata" in r.text
    assert "claude-opus-4-7" in r.text


@pytest.mark.asyncio
async def test_usage_events_csv_export_neutralizes_formula_cells(authed_client):
    await _insert_event(
        user_id="=cmd|' /C calc'!A0",
        agent_name="@malicious-agent",
        model_name="+malicious-model",
        total_cost_usd=1.25,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/events.csv?range=7d")

    assert r.status_code == 200
    row = next(csv.DictReader(io.StringIO(r.text)))
    assert row["user_id"] == "'=cmd|' /C calc'!A0"
    assert row["agent_name"] == "'@malicious-agent"
    assert row["model_name"] == "'+malicious-model"
