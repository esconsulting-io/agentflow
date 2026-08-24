"""Integration tests for ``GET /api/v1/admin/usage/summary``.

Exercises the endpoint end-to-end against a real tenant Postgres:

- Aggregates ``llm_usage_events`` into totals + per-day/model/user/agent
  breakdowns with correct sums and ordering.
- Range filter honours the window lower bound and ``all`` returns every
  row.
- Empty-state returns zeros, not nulls.
- Tenant scoping: events attributed to a different tenant do not leak
  into the caller's rollup.
- Durable usage rows drive displayed cost; reservation counters stay out of the
  customer-facing summary contract.

Requires a real ``DATABASE_URL`` and an explicit disposable ``TENANT``. In
GitHub Actions only, the tenant is derived from the ephemeral CI database name
so this file's cost-summary contract tests run in hosted CI without enabling
every tenant-mutating integration test. Clears usage source tables before +
after each test for isolation and resets budget reservations so sibling tests
cannot pollute assertions that prove reservation state stays out of the summary
contract.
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
from sqlalchemy.engine import make_url

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from config.settings import LLM_BUDGET_PER_TENANT
from framework.billing.pricing import compute_cost
from framework.database.connection import get_database, set_current_tenant
from framework.llm import litellm_service
from framework.llm.litellm_service import (
    _budget_key,
    _user_budget_key,
)
from framework.llm.model_registry import clear_spec_overrides
from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE, _record_llm_usage
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    canonical_usage_payload_fields,
)
from tests.utils.known_usage_costs import (
    KNOWN_EXPECTED_QUERY_COSTS,
    KNOWN_PRICE_MODEL,
    KNOWN_TOTAL_COST_USD,
    KNOWN_TOTAL_INPUT_TOKENS,
    KNOWN_TOTAL_OUTPUT_TOKENS,
    KNOWN_TOTAL_TOKENS,
    KNOWN_USAGE_QUERIES,
    install_known_price_model,
)


def _github_actions_database_tenant() -> str:
    if os.getenv("GITHUB_ACTIONS") != "true":
        return ""
    database_url = os.getenv("DATABASE_URL", "")
    if not database_url:
        return ""
    return make_url(database_url).database or ""


TENANT = os.getenv("TENANT") or _github_actions_database_tenant()
OTHER_TENANT = "other-tenant"
_CONFIGURED_REDIS_URL = os.getenv("REDIS_URL")
_ALLOW_SYNCLY_USAGE_SUMMARY_TESTS = (
    os.getenv("ALLOW_USAGE_SUMMARY_TESTS_ON_SYNCLY") == "1" or os.getenv("GITHUB_ACTIONS") == "true"
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
    pytest.mark.skipif(
        not TENANT,
        reason="Explicit disposable TENANT required because usage source tables are cleared",
    ),
    pytest.mark.skipif(
        TENANT.lower() == "syncly" and not _ALLOW_SYNCLY_USAGE_SUMMARY_TESTS,
        reason="Refusing to clear usage tables in TENANT=syncly without ALLOW_USAGE_SUMMARY_TESTS_ON_SYNCLY=1",
    ),
]

SUMMARY_TOTALS_INTERNAL_FIELDS = ("provider_event_cost_usd",)
SUMMARY_BUDGET_INTERNAL_FIELDS = (
    "provider_monthly_cost_usd",
    "live_enforcement_counter_usd",
    "enforcement_drift_usd",
    "monthly_spend_usd",
    "current_spend_usd",
    "live_monthly_spend_usd",
    "monthly_spend_source",
)
SUMMARY_USER_INTERNAL_FIELDS = (
    "provider_monthly_cost_usd",
    "live_enforcement_counter_usd",
    "monthly_enforcement_drift_usd",
    "monthly_spend_usd",
    "current_spend_usd",
    "live_monthly_spend_usd",
    "monthly_spend_source",
)


@pytest.fixture(autouse=True)
def _use_real_budget_redis(clean_test_environment, monkeypatch):
    if _CONFIGURED_REDIS_URL:
        monkeypatch.setattr(litellm_service, "REDIS_URL", _CONFIGURED_REDIS_URL)
        monkeypatch.setattr(litellm_service, "_budget_redis", None)
        monkeypatch.setattr(litellm_service, "_budget_redis_checked", False)


def _assert_absent(payload: dict[str, object], fields: tuple[str, ...]) -> None:
    for field in fields:
        assert field not in payload


def _freeze_usage_summary_clock(monkeypatch: pytest.MonkeyPatch, frozen_now: datetime) -> datetime:
    import app.endpoints.usage as usage_endpoint

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen_now.replace(tzinfo=None)
            return frozen_now.astimezone(tz)

    monkeypatch.setattr(usage_endpoint, "datetime", FixedDateTime)
    return frozen_now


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

    The Cost summary intentionally reads only ``llm_usage_events`` for spend,
    but several tests insert ``execution_metrics`` rows to prove they do not
    inflate dashboard costs.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.execute(sa.text("DELETE FROM tenant_month_spend"))
        await session.execute(sa.text("DELETE FROM persistence_outbox"))
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.execute(sa.text("DELETE FROM conversations WHERE id LIKE 'usage_conv_%'"))
        await session.execute(sa.text("DELETE FROM agents WHERE id LIKE 'usage_agent_%'"))
        await session.execute(sa.text("DELETE FROM user_budget_config"))
        await session.commit()
    yield
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.execute(sa.text("DELETE FROM tenant_month_spend"))
        await session.execute(sa.text("DELETE FROM persistence_outbox"))
        await session.execute(sa.text("DELETE FROM execution_metrics"))
        await session.execute(sa.text("DELETE FROM conversations WHERE id LIKE 'usage_conv_%'"))
        await session.execute(sa.text("DELETE FROM agents WHERE id LIKE 'usage_agent_%'"))
        await session.execute(sa.text("DELETE FROM user_budget_config"))
        await session.commit()


@pytest.fixture(autouse=True)
async def _reset_budget_reservations():
    """Clear reservation backends so budget assertions are deterministic.

    Actual spend assertions read ``llm_usage_events``. The Redis/in-memory
    budget keys are reservation-only, but still need clearing so an interrupted
    test cannot leave in-flight allowance behind.
    """
    await _clear_budget_state()
    yield
    await _clear_budget_state()


async def _clear_budget_state() -> None:
    r = litellm_service._get_budget_redis()
    if r is not None:
        for tenant in (TENANT, OTHER_TENANT):
            with contextlib.suppress(Exception):
                await r.delete(_budget_key(tenant))
            with contextlib.suppress(Exception):
                await r.delete(_user_budget_key(tenant, canonical_test_user_id("auth0|alice")))


@pytest.fixture
def known_price_model():
    """Install a deterministic test-only price sheet for summary math tests."""
    clear_spec_overrides()
    install_known_price_model()
    try:
        yield KNOWN_PRICE_MODEL
    finally:
        clear_spec_overrides()


@pytest.fixture
def authed_client():
    """Client with Auth0 dependency overridden to ``TENANT``.

    See test_brand_profile_endpoints.py admin_client for the dev-bypass rationale.
    """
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
def non_admin_client():
    """Client with a non-admin user override."""
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|viewer"),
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
    user_id: str | None = canonical_test_user_id("auth0|alice"),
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
            pricing_version, success, metadata,
            """
        + CANONICAL_USAGE_COLUMNS_SQL
        + """
        ) VALUES (
            COALESCE(:created_at, NOW()), :tenant_name, :user_id, :principal_type,
            :agent_id, :agent_name, :conversation_id, :provider, :model_name,
            :input_tokens, :output_tokens, :cached_tokens, :cache_write_tokens, :reasoning_tokens,
            :input_cost_usd, :output_cost_usd, :total_cost_usd,
            :pricing_version, :success, CAST(:metadata AS JSONB),
            """
        + CANONICAL_USAGE_VALUES_SQL
        + """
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
                **canonical_usage_params(tenant_name=tenant, created_at=created_at),
            },
        )
        await session.commit()


async def _record_known_priced_query(
    *,
    query_id: str,
    model_name: str,
    user_id: str,
    agent_id: str,
    agent_name: str,
    input_tokens: int,
    output_tokens: int,
    created_at: datetime,
) -> dict[str, object]:
    breakdown = compute_cost(model_name=model_name, input_tokens=input_tokens, output_tokens=output_tokens)
    await _record_llm_usage(
        {
            "usage_event_key": f"usage_known_price_{query_id}",
            "created_at": created_at.isoformat(),
            "tenant_name": TENANT,
            "user_id": canonical_test_user_id(user_id),
            "principal_type": "human",
            "agent_id": agent_id,
            "agent_name": agent_name,
            "provider": "openai",
            "model_name": model_name,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "input_cost_usd": breakdown["input_cost_usd"],
            "output_cost_usd": breakdown["output_cost_usd"],
            "cached_cost_usd": breakdown["cached_cost_usd"],
            "cache_write_cost_usd": breakdown["cache_write_cost_usd"],
            "total_cost_usd": breakdown["total_cost_usd"],
            "pricing_version": breakdown["pricing_version"],
            "pricing_basis": breakdown["pricing_basis"],
            "success": True,
            "metadata": {"query_id": query_id},
            # A usage row without a budget subject is rejected once the canonical
            # schema is active, which a migrated database is from the start.
            **canonical_usage_payload_fields(tenant_name=TENANT, created_at=created_at),
        }
    )
    return breakdown


async def _insert_agent_conversation(
    *,
    agent_id: str,
    agent_name: str,
    conversation_id: str,
    user_id: str | None = canonical_test_user_id("auth0|alice"),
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


async def _insert_execution_metric(
    *,
    user_id: str | None = canonical_test_user_id("auth0|alice"),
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
    """Insert an ``execution_metrics`` row that must not count as recorded spend."""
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


async def _insert_pending_usage_outbox(
    *,
    user_id: str | None = "auth0|alice",
    total_cost_usd: float = 0.75,
    usage_event_key: str | None = None,
) -> None:
    db = await get_database()
    payload = {
        "usage_event_key": usage_event_key or f"usage_pending_{uuid.uuid4().hex[:12]}",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tenant_name": TENANT,
        "user_id": user_id,
        "principal_type": "human",
        "agent_id": "agent_a",
        "agent_name": "MainAgent",
        "provider": "anthropic",
        "model_name": "claude-opus-4-7",
        "input_tokens": 100,
        "output_tokens": 200,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "input_cost_usd": 0.1,
        "output_cost_usd": total_cost_usd - 0.1,
        "total_cost_usd": total_cost_usd,
        "pricing_version": "2026-04-23",
        "pricing_basis": {},
        "success": True,
        "metadata": {},
    }
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO persistence_outbox (
                    handler,
                    payload,
                    usage_event_key,
                    usage_tenant_name,
                    usage_user_id,
                    usage_principal_type,
                    usage_created_at,
                    usage_total_cost_usd,
                    usage_budget_subject_key,
                    usage_attribution_subject_key,
                    usage_budget_period_start
                )
                VALUES (
                    :handler,
                    CAST(:payload AS JSONB),
                    :usage_event_key,
                    :tenant_name,
                    :user_id,
                    :principal_type,
                    :created_at,
                    :total_cost_usd,
                    :budget_subject_key,
                    :attribution_subject_key,
                    :budget_period_start
                )
                """
            ),
            {
                "handler": HANDLER_RECORD_LLM_USAGE,
                "payload": json.dumps(payload),
                "usage_event_key": payload["usage_event_key"],
                "tenant_name": payload["tenant_name"],
                "user_id": payload["user_id"],
                "principal_type": payload["principal_type"],
                "created_at": datetime.fromisoformat(payload["created_at"]),
                "total_cost_usd": payload["total_cost_usd"],
                # A queued usage write carries the same subject the row will,
                # otherwise the outbox is fenced the same way the table is.
                **{
                    key: value
                    for key, value in canonical_usage_params(
                        tenant_name=payload["tenant_name"],
                        created_at=datetime.fromisoformat(payload["created_at"]),
                    ).items()
                    if key
                    in {
                        "budget_subject_key",
                        "attribution_subject_key",
                        "budget_period_start",
                    }
                },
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
    _assert_absent(totals, SUMMARY_TOTALS_INTERNAL_FIELDS)

    budget = body["budget"]
    assert budget["tenant_cap_usd"] == 100.0
    assert budget["recorded_monthly_cost_usd"] == 0.0
    assert budget["remaining_usd"] == 100.0
    assert budget["percent_used"] == 0.0
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)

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
        r = await client.get(
            "/api/v1/admin/usage/user-breakdown",
            params={"range": "7d", "user_id": canonical_test_user_id("auth0|missing")},
        )

    assert r.status_code == 200
    body = r.json()
    assert body["range"] == "7d"
    assert body["user_id"] == canonical_test_user_id("auth0|missing")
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
            user_id=canonical_test_user_id("auth0|alice"),
            agent_id="agent_main",
            agent_name="MainAgent",
            model_name="claude-opus-4-7",
            total_cost_usd=1.0,
            input_tokens=100,
            output_tokens=200,
        )
    await _insert_event(
        created_at=day0,
        user_id=canonical_test_user_id("auth0|bob"),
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
            user_id=canonical_test_user_id("auth0|alice"),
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
            user_id=canonical_test_user_id("auth0|bob"),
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
        (canonical_test_user_id("auth0|alice"), 6),
        (canonical_test_user_id("auth0|bob"), 4),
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
    expected_by_day_model_costs = {
        (day2.strftime("%Y-%m-%d"), "claude-sonnet-4-5"): 1.5,
        (day1.strftime("%Y-%m-%d"), "claude-opus-4-7"): 3.0,
        (day0.strftime("%Y-%m-%d"), "claude-opus-4-7"): 3.0,
        (day0.strftime("%Y-%m-%d"), "claude-sonnet-4-5"): 0.5,
    }
    assert set(by_day_model) == set(expected_by_day_model_costs)
    for key, expected_cost_usd in expected_by_day_model_costs.items():
        assert by_day_model[key]["cost_usd"] == pytest.approx(expected_cost_usd)


@pytest.mark.asyncio
async def test_known_priced_queries_flow_to_usage_summary(authed_client, known_price_model):
    """Known token counts and test-only rates produce exact Cost tab summary values."""
    occurred_at = datetime.now(timezone.utc)
    expected_costs = []
    for spec in KNOWN_USAGE_QUERIES:
        breakdown = await _record_known_priced_query(model_name=known_price_model, created_at=occurred_at, **spec)
        expected_costs.append(breakdown["total_cost_usd"])

    # Test rates are $0.01/1K input tokens and $0.02/1K output tokens:
    # q1 = $0.010 + $0.010, q2 = $0.020 + $0.020, q3 = $0.005 + $0.060.
    assert expected_costs == pytest.approx(KNOWN_EXPECTED_QUERY_COSTS, abs=1e-12)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["range"] == "7d"

    totals = body["totals"]
    assert totals["cost_usd"] == pytest.approx(KNOWN_TOTAL_COST_USD, abs=1e-12)
    assert totals["input_tokens"] == KNOWN_TOTAL_INPUT_TOKENS
    assert totals["output_tokens"] == KNOWN_TOTAL_OUTPUT_TOKENS
    assert totals["total_tokens"] == KNOWN_TOTAL_TOKENS
    assert totals["requests"] == 3
    assert totals["failed_requests"] == 0

    model_row = body["by_model"][0]
    assert model_row["provider"] == "openai"
    assert model_row["model"] == known_price_model
    assert model_row["cost_usd"] == pytest.approx(KNOWN_TOTAL_COST_USD, abs=1e-12)
    assert model_row["input_tokens"] == KNOWN_TOTAL_INPUT_TOKENS
    assert model_row["output_tokens"] == KNOWN_TOTAL_OUTPUT_TOKENS
    assert model_row["requests"] == 3

    today = occurred_at.strftime("%Y-%m-%d")
    by_day = {row["date"]: row for row in body["by_day"]}
    assert by_day[today]["cost_usd"] == pytest.approx(KNOWN_TOTAL_COST_USD, abs=1e-12)
    assert by_day[today]["input_tokens"] == KNOWN_TOTAL_INPUT_TOKENS
    assert by_day[today]["output_tokens"] == KNOWN_TOTAL_OUTPUT_TOKENS
    assert by_day[today]["requests"] == 3

    by_day_model = {(row["date"], row["model"]): row for row in body["by_day_model"]}
    assert by_day_model[(today, known_price_model)]["cost_usd"] == pytest.approx(KNOWN_TOTAL_COST_USD, abs=1e-12)
    assert by_day_model[(today, known_price_model)]["input_tokens"] == KNOWN_TOTAL_INPUT_TOKENS
    assert by_day_model[(today, known_price_model)]["output_tokens"] == KNOWN_TOTAL_OUTPUT_TOKENS

    by_user = {row["user_id"]: row for row in body["by_user"]}
    assert by_user[canonical_test_user_id("auth0|alice")]["cost_usd"] == pytest.approx(0.06, abs=1e-12)
    assert by_user[canonical_test_user_id("auth0|alice")]["requests"] == 2
    assert by_user[canonical_test_user_id("auth0|bob")]["cost_usd"] == pytest.approx(0.065, abs=1e-12)
    assert by_user[canonical_test_user_id("auth0|bob")]["requests"] == 1

    by_agent = {row["agent_name"]: row for row in body["by_agent"]}
    assert by_agent["MainAgent"]["cost_usd"] == pytest.approx(0.085, abs=1e-12)
    assert by_agent["MainAgent"]["requests"] == 2
    assert by_agent["ResearchAgent"]["cost_usd"] == pytest.approx(0.04, abs=1e-12)
    assert by_agent["ResearchAgent"]["requests"] == 1

    budget = body["budget"]
    assert budget["recorded_monthly_cost_usd"] == pytest.approx(KNOWN_TOTAL_COST_USD, abs=1e-12)
    assert budget["remaining_usd"] == pytest.approx(
        max(budget["tenant_cap_usd"] - KNOWN_TOTAL_COST_USD, 0.0),
        abs=1e-12,
    )
    assert budget["percent_used"] == pytest.approx(
        (KNOWN_TOTAL_COST_USD / budget["tenant_cap_usd"] * 100.0) if budget["tenant_cap_usd"] > 0 else 0.0,
        abs=1e-12,
    )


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
async def test_usage_summary_by_agent_prefers_explicit_usage_row_agent(authed_client):
    main_agent_id = "usage_agent_main"
    snowflake_agent_id = "usage_agent_snowflake"
    conversation_id = "usage_conv_snowflake"

    await _insert_agent_conversation(
        agent_id=snowflake_agent_id,
        agent_name="Usage Summary SnowflakeAgent",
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
    assert main_agent_id in by_agent
    assert snowflake_agent_id not in by_agent
    assert by_agent[main_agent_id]["agent_name"] == "MainAgent"
    assert by_agent[main_agent_id]["requests"] == 1
    assert by_agent[main_agent_id]["cost_usd"] == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_usage_summary_by_agent_uses_conversation_agent_only_without_row_attribution(authed_client):
    conversation_agent_id = "usage_agent_snowflake"
    conversation_id = "usage_conv_snowflake"

    await _insert_agent_conversation(
        agent_id=conversation_agent_id,
        agent_name="Usage Summary SnowflakeAgent",
        conversation_id=conversation_id,
    )
    await _insert_event(
        agent_id=None,
        agent_name=None,
        conversation_id=conversation_id,
        total_cost_usd=1.5,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    by_agent = {row["agent_id"]: row for row in r.json()["by_agent"]}
    assert list(by_agent) == [conversation_agent_id]
    assert by_agent[conversation_agent_id]["agent_name"] == "Usage Summary SnowflakeAgent"
    assert by_agent[conversation_agent_id]["requests"] == 1
    assert by_agent[conversation_agent_id]["cost_usd"] == pytest.approx(1.5)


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
async def test_by_agent_name_only_row_inside_parent_conversation_keeps_named_agent(authed_client):
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO agents (id, name, is_system_agent, is_active)
                VALUES
                    ('usage_agent_main', 'Usage Test MainAgent', false, true),
                    ('usage_agent_sub', 'Usage Test SubAgent', false, true)
                """
            )
        )
        await session.commit()

    await _insert_agent_conversation(
        agent_id="usage_agent_main",
        agent_name="Usage Test MainAgent",
        conversation_id="usage_conv_parent",
    )
    await _insert_event(
        agent_id=None,
        agent_name="Usage Test SubAgent",
        conversation_id="usage_conv_parent",
        total_cost_usd=1.5,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200, r.text
    by_agent = {row["agent_id"]: row for row in r.json()["by_agent"]}
    assert "usage_agent_sub" in by_agent
    assert "usage_agent_main" not in by_agent
    assert by_agent["usage_agent_sub"]["agent_name"] == "Usage Test SubAgent"
    assert by_agent["usage_agent_sub"]["requests"] == 1
    assert by_agent["usage_agent_sub"]["cost_usd"] == pytest.approx(1.5)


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
    await _insert_event(tenant=TENANT, total_cost_usd=1.0, user_id=canonical_test_user_id("auth0|alice"))
    await _insert_event(tenant=OTHER_TENANT, total_cost_usd=99.0, user_id=canonical_test_user_id("auth0|mallory"))

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = r.json()
    assert r.status_code == 200
    assert body["totals"]["requests"] == 1
    assert body["totals"]["cost_usd"] == pytest.approx(1.0)
    user_ids = {u["user_id"] for u in body["by_user"]}
    assert user_ids == {canonical_test_user_id("auth0|alice")}


@pytest.mark.asyncio
async def test_budget_summary_ignores_live_counter_diagnostics(authed_client):
    """The Cost dashboard exposes durable recorded spend only."""

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    body = r.json()
    budget = r.json()["budget"]
    assert r.status_code == 200
    assert budget["tenant_cap_usd"] == 100.0
    assert budget["recorded_monthly_cost_usd"] == pytest.approx(0.0)
    assert budget["remaining_usd"] == pytest.approx(100.0)
    assert budget["percent_used"] == pytest.approx(0.0)
    _assert_absent(body["totals"], SUMMARY_TOTALS_INTERNAL_FIELDS)
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_enforcement_reconciliation_explains_pending_outbox_and_reservations(authed_client, monkeypatch):
    await _insert_event(user_id="auth0|alice", total_cost_usd=1.25)
    await _insert_pending_usage_outbox(
        user_id="auth0|alice",
        total_cost_usd=0.75,
        usage_event_key="usage_pending_alice_duplicate",
    )
    await _insert_pending_usage_outbox(user_id=" auth0|malformed ", total_cost_usd=0.4)
    await _insert_pending_usage_outbox(user_id="   ", total_cost_usd=0.2)
    redis = litellm_service._get_budget_redis()
    assert redis is not None
    tenant_key = litellm_service._budget_key(TENANT)
    alice_key = litellm_service._user_budget_key(TENANT, "auth0|alice")
    try:
        await redis.set(tenant_key, 0.5)
        await redis.set(alice_key, 0.25)

        async with authed_client as client:
            summary = await client.get("/api/v1/admin/usage/summary?range=7d")
            diagnostics = await client.get("/api/v1/admin/usage/enforcement-reconciliation")

        assert summary.status_code == 200, summary.text
        assert summary.json()["budget"]["recorded_monthly_cost_usd"] == pytest.approx(1.25)
        tenant_enforcement_spend, alice_enforcement_spend = await litellm_service._recorded_monthly_usage_spends(
            TENANT,
            "auth0|alice",
        )
        assert tenant_enforcement_spend == pytest.approx(2.6)
        assert alice_enforcement_spend == pytest.approx(2.0)
        assert diagnostics.status_code == 200, diagnostics.text
        body = diagnostics.json()
        assert body["tenant_name"] == TENANT
        assert body["tenant"]["recorded_spend_usd"] == pytest.approx(1.25)
        assert body["tenant"]["pending_spend_usd"] == pytest.approx(1.35)
        assert body["tenant"]["reserved_spend_usd"] == pytest.approx(0.5)
        assert body["tenant"]["enforcement_spend_usd"] == pytest.approx(3.1)
        user_rows = body["principals"]
        alice = {row["principal_id"]: row for row in user_rows if row["principal_id"]}["auth0|alice"]
        assert alice["recorded_spend_usd"] == pytest.approx(1.25)
        assert alice["pending_spend_usd"] == pytest.approx(0.75)
        assert alice["reserved_spend_usd"] == pytest.approx(0.25)
        assert alice["enforcement_spend_usd"] == pytest.approx(2.25)
        malformed = sorted(
            (row for row in user_rows if row["principal_id"] is None),
            key=lambda row: row["pending_spend_usd"],
            reverse=True,
        )
        assert len(malformed) == 2
        assert [row["pending_spend_usd"] for row in malformed] == pytest.approx([0.4, 0.2])
        assert all(row["recorded_spend_usd"] == pytest.approx(0.0) for row in malformed)
        assert all(row["reserved_spend_usd"] == pytest.approx(0.0) for row in malformed)
        assert [row["enforcement_spend_usd"] for row in malformed] == pytest.approx([0.4, 0.2])
        assert all(row["can_update"] is False for row in malformed)
        assert all("update_denial_reason" not in row for row in malformed)
    finally:
        await redis.delete(tenant_key, alice_key)


@pytest.mark.asyncio
async def test_enforcement_reconciliation_counts_mixed_principal_reservation_once(authed_client):
    user_id = canonical_test_user_id("auth0|mixed")
    await _insert_event(user_id=user_id, principal_type="human", total_cost_usd=1.0)
    await _insert_event(user_id=user_id, principal_type="service", total_cost_usd=2.0)

    redis = litellm_service._get_budget_redis()
    assert redis is not None
    tenant_key = litellm_service._budget_key(TENANT)
    user_key = litellm_service._user_budget_key(TENANT, user_id)
    try:
        await redis.set(tenant_key, 0.5)
        await redis.set(user_key, 0.25)

        async with authed_client as client:
            response = await client.get("/api/v1/admin/usage/enforcement-reconciliation")

        assert response.status_code == 200, response.text
        body = response.json()
        mixed_rows = [row for row in body["principals"] if row["principal_id"] == user_id]
        assert len(mixed_rows) == 1
        mixed = mixed_rows[0]
        assert mixed["principal_kind"] == "mixed"
        assert mixed["recorded_spend_usd"] == pytest.approx(3.0)
        assert mixed["reserved_spend_usd"] == pytest.approx(0.25)
        assert mixed["enforcement_spend_usd"] == pytest.approx(3.25)
        assert body["tenant"]["enforcement_spend_usd"] == pytest.approx(3.5)
    finally:
        await redis.delete(tenant_key, user_key)


@pytest.mark.asyncio
async def test_budget_and_user_cap_math_use_recorded_spend_not_live_counter(authed_client):
    """Customer-facing range/month spend comes only from recorded usage rows."""
    await _insert_event(
        created_at=datetime.now(timezone.utc),
        user_id=canonical_test_user_id("auth0|alice"),
        principal_type="human",
        total_cost_usd=36.45,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=30d")

    body = r.json()
    assert r.status_code == 200
    budget = body["budget"]
    assert body["totals"]["cost_usd"] >= budget["recorded_monthly_cost_usd"]
    _assert_absent(body["totals"], SUMMARY_TOTALS_INTERNAL_FIELDS)
    assert budget["recorded_monthly_cost_usd"] == pytest.approx(36.45)
    assert budget["remaining_usd"] == pytest.approx(63.55)
    assert budget["percent_used"] == pytest.approx(36.45)
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)

    alice = next(row for row in body["by_user"] if row["user_id"] == canonical_test_user_id("auth0|alice"))
    assert alice["cost_usd"] >= alice["recorded_monthly_cost_usd"]
    assert alice["recorded_monthly_cost_usd"] == pytest.approx(36.45)
    assert alice["user_cap_remaining_usd"] == pytest.approx(63.55)
    assert alice["user_cap_percent_used"] == pytest.approx(36.45)
    _assert_absent(alice, SUMMARY_USER_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_budget_scoped_to_caller_tenant_not_cross_tenant(authed_client):
    """Spend recorded for another tenant must not leak into the caller's budget."""
    await _insert_event(tenant=OTHER_TENANT, total_cost_usd=99.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    assert r.json()["budget"]["recorded_monthly_cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_budget_reflects_per_tenant_override_not_env_default(authed_client):
    """Setting a per-tenant cap via /admin/budget must surface in the dashboard."""
    from framework.services.tenant_config_service import (
        invalidate_tenant_cache,
        set_tenant_monthly_budget,
    )

    await set_tenant_monthly_budget(250.0, updated_by=canonical_test_user_id("auth0|test"))
    invalidate_tenant_cache()  # belt-and-braces; set_* already busts
    try:
        await _insert_event(total_cost_usd=50.0)

        async with authed_client as client:
            r = await client.get("/api/v1/admin/usage/summary?range=7d")

        budget = r.json()["budget"]
        assert r.status_code == 200
        assert budget["tenant_cap_usd"] == 250.0  # per-tenant override, not env default 100.0
        assert budget["recorded_monthly_cost_usd"] == pytest.approx(50.0)
        assert budget["remaining_usd"] == pytest.approx(200.0)
        assert budget["percent_used"] == pytest.approx(20.0)
        _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)
    finally:
        # Always clear the override so sibling tests (e.g. empty-state) that
        # assert ``tenant_cap_usd == 100.0`` don't fail with a confusing leak when
        # one of the above assertions throws.
        await set_tenant_monthly_budget(None, updated_by=canonical_test_user_id("auth0|test"))


@pytest.mark.asyncio
async def test_by_user_uses_recorded_monthly_spend_not_reservation_state(authed_client):
    """Per-user cost rows use durable spend and hide internal reservation state."""
    from framework.services.user_budget_service import set_user_monthly_budget

    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 12.5, updated_by=canonical_test_user_id("auth0|admin")
    )
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), principal_type="human", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    alice = r.json()["by_user"][0]
    assert alice["user_id"] == canonical_test_user_id("auth0|alice")
    assert alice["user_cap_usd"] == pytest.approx(12.5)
    assert alice["tenant_cap_usd"] == pytest.approx(LLM_BUDGET_PER_TENANT)
    assert alice["recorded_monthly_cost_usd"] == pytest.approx(1.25)
    assert alice["user_cap_remaining_usd"] == pytest.approx(11.25)
    assert alice["user_cap_percent_used"] == pytest.approx(10.0)
    _assert_absent(alice, SUMMARY_USER_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_by_user_includes_current_month_spend_for_users_outside_selected_range(authed_client, monkeypatch):
    now = _freeze_usage_summary_clock(monkeypatch, datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc))
    await _insert_event(
        created_at=now - timedelta(days=10),
        user_id=canonical_test_user_id("auth0|alice"),
        principal_type="human",
        total_cost_usd=4.0,
    )
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|bob"),
        principal_type="human",
        total_cost_usd=1.0,
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    by_user = {row["user_id"]: row for row in r.json()["by_user"]}
    assert by_user[canonical_test_user_id("auth0|bob")]["cost_usd"] == pytest.approx(1.0)
    assert by_user[canonical_test_user_id("auth0|bob")]["recorded_monthly_cost_usd"] == pytest.approx(1.0)
    assert by_user[canonical_test_user_id("auth0|alice")]["cost_usd"] == pytest.approx(0.0)
    assert by_user[canonical_test_user_id("auth0|alice")]["requests"] == 0
    assert by_user[canonical_test_user_id("auth0|alice")]["recorded_monthly_cost_usd"] == pytest.approx(4.0)
    assert r.json()["budget"]["recorded_monthly_cost_usd"] == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_by_user_preserves_exact_recorded_user_ids(authed_client):
    """Structured user ids are billing keys, so the endpoint must not repair them."""
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), total_cost_usd=1.0)
    await _insert_event(user_id=" auth0|alice ", total_cost_usd=2.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    by_user = {row["user_id"]: row for row in r.json()["by_user"]}
    assert by_user[canonical_test_user_id("auth0|alice")]["cost_usd"] == pytest.approx(1.0)
    assert by_user[canonical_test_user_id("auth0|alice")]["recorded_monthly_cost_usd"] == pytest.approx(1.0)
    assert by_user[canonical_test_user_id("auth0|alice")]["budget_editable"] is True
    assert by_user[" auth0|alice "]["cost_usd"] == pytest.approx(2.0)
    assert by_user[" auth0|alice "]["recorded_monthly_cost_usd"] == pytest.approx(2.0)
    assert by_user[" auth0|alice "]["budget_editable"] is False


@pytest.mark.asyncio
async def test_by_user_reports_user_and_tenant_caps_separately(authed_client):
    """User rows expose both independent caps when the tenant budget is lower."""
    from framework.services.tenant_config_service import set_tenant_monthly_budget
    from framework.services.user_budget_service import set_user_monthly_budget

    await set_tenant_monthly_budget(10.0, updated_by=canonical_test_user_id("auth0|admin"))
    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 12.5, updated_by=canonical_test_user_id("auth0|admin")
    )
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), principal_type="human", total_cost_usd=1.25)

    try:
        async with authed_client as client:
            r = await client.get("/api/v1/admin/usage/summary?range=7d")

        assert r.status_code == 200
        alice = r.json()["by_user"][0]
        assert alice["user_cap_usd"] == pytest.approx(12.5)
        assert alice["tenant_cap_usd"] == pytest.approx(10.0)
        assert alice["user_cap_remaining_usd"] == pytest.approx(11.25)
        assert alice["user_cap_percent_used"] == pytest.approx(10.0)
    finally:
        await set_tenant_monthly_budget(None, updated_by=canonical_test_user_id("auth0|admin"))


@pytest.mark.asyncio
async def test_by_user_zero_default_budget_returns_zero_remaining_and_percent(authed_client, monkeypatch):
    """A configured zero default is still a known cap, not an unattributed user."""
    import app.endpoints.usage as usage_endpoint

    monkeypatch.setattr(usage_endpoint, "LLM_BUDGET_PER_USER", 0.0)
    await _insert_event(user_id=canonical_test_user_id("auth0|alice"), principal_type="human", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    alice = r.json()["by_user"][0]
    assert alice["user_cap_usd"] == pytest.approx(0.0)
    assert alice["user_cap_remaining_usd"] == pytest.approx(0.0)
    assert alice["user_cap_percent_used"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_by_user_blank_user_id_does_not_load_budget_override(authed_client):
    """Malformed blank attribution should not turn the summary endpoint into a 500."""
    await _insert_event(user_id="   ", principal_type="human", total_cost_usd=1.25)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    row = r.json()["by_user"][0]
    assert row["user_id"] is None
    assert row["user_cap_usd"] is None
    assert row["user_cap_remaining_usd"] is None
    assert row["user_cap_percent_used"] is None
    assert row["recorded_monthly_cost_usd"] == pytest.approx(0.0)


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
async def test_execution_metrics_do_not_feed_cost_summary_when_usage_events_are_empty(authed_client):
    """Execution metrics alone must not create recorded spend."""
    now = datetime.now(timezone.utc)
    await _insert_execution_metric(
        timestamp=now,
        user_id=canonical_test_user_id("auth0|alice"),
        agent_id="usage_agent_main",
        agent_name="Usage Test MainAgent",
        model_name="claude-opus-4-7",
        input_tokens=100,
        output_tokens=200,
        total_cost_usd=1.25,
    )
    await _insert_execution_metric(
        timestamp=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|bob"),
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
    assert body["totals"]["cost_usd"] == pytest.approx(0.0)
    assert body["totals"]["input_tokens"] == 0
    assert body["totals"]["output_tokens"] == 0
    assert body["totals"]["requests"] == 0
    _assert_absent(body["totals"], SUMMARY_TOTALS_INTERNAL_FIELDS)
    assert body["by_model"] == []
    assert body["by_user"] == []
    assert body["by_agent"] == []
    assert body["budget"]["recorded_monthly_cost_usd"] == pytest.approx(0.0)
    _assert_absent(body["budget"], SUMMARY_BUDGET_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_execution_metrics_do_not_stack_on_usage_events(authed_client, monkeypatch):
    """Cost summary counts provider usage events, not execution-metric estimates."""
    now = _freeze_usage_summary_clock(monkeypatch, datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc))
    await _insert_execution_metric(timestamp=now - timedelta(days=2), total_cost_usd=2.0)
    await _insert_event(created_at=now - timedelta(days=1), total_cost_usd=3.0)
    await _insert_execution_metric(timestamp=now, total_cost_usd=99.0)

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/summary?range=7d")

    assert r.status_code == 200
    totals = r.json()["totals"]
    assert totals["requests"] == 1
    assert totals["cost_usd"] == pytest.approx(3.0)
    _assert_absent(totals, SUMMARY_TOTALS_INTERNAL_FIELDS)
    budget = r.json()["budget"]
    assert budget["recorded_monthly_cost_usd"] == pytest.approx(3.0)
    _assert_absent(budget, SUMMARY_BUDGET_INTERNAL_FIELDS)


@pytest.mark.asyncio
async def test_usage_events_endpoint_returns_paginated_durable_events(authed_client):
    await _insert_event(
        user_id=canonical_test_user_id("auth0|alice"), model_name="claude-opus-4-7", total_cost_usd=1.25
    )
    await _insert_event(
        user_id=canonical_test_user_id("auth0|bob"), model_name="claude-sonnet-4-5", total_cost_usd=0.75
    )

    async with authed_client as client:
        r = await client.get("/api/v1/admin/usage/events?range=7d&limit=1&offset=0")
        body = r.json()
        assert r.status_code == 200
        assert body["total"] is None
        assert body["offset"] == 0
        assert body["limit"] == 1
        assert body["has_more"] is True
        assert body["next_cursor"]
        assert len(body["events"]) == 1
        assert body["events"][0]["pricing_version"] == "2026-04-23"

        await _insert_event(
            user_id=canonical_test_user_id("auth0|newer"),
            model_name="newer-than-first-page",
            total_cost_usd=9.0,
        )
        second = await client.get(
            "/api/v1/admin/usage/events",
            params={"range": "7d", "limit": 1, "cursor": body["next_cursor"]},
        )

    second_body = second.json()
    assert second.status_code == 200
    assert second_body["events"][0]["id"] != body["events"][0]["id"]
    assert second_body["events"][0]["model_name"] != "newer-than-first-page"


@pytest.mark.asyncio
async def test_usage_events_cursor_is_bound_to_filters(authed_client):
    await _insert_event(provider="openai", model_name="gpt-5.5", total_cost_usd=1.0)
    await _insert_event(provider="openai", model_name="gpt-5.4", total_cost_usd=1.0)

    async with authed_client as client:
        first = await client.get(
            "/api/v1/admin/usage/events",
            params={"range": "7d", "limit": 1, "provider": "openai"},
        )
        cursor = first.json()["next_cursor"]
        mismatched = await client.get(
            "/api/v1/admin/usage/events",
            params={"range": "7d", "limit": 1, "provider": "anthropic", "cursor": cursor},
        )

    assert first.status_code == 200
    assert cursor
    assert mismatched.status_code == 400
    assert mismatched.json()["detail"] == "Invalid or mismatched usage-events cursor."


@pytest.mark.asyncio
async def test_usage_user_breakdown_aggregates_selected_user_by_model(authed_client):
    now = datetime.now(timezone.utc)
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|alice"),
        provider="openai",
        model_name="gpt-5.5",
        input_tokens=100,
        output_tokens=50,
        total_cost_usd=1.25,
    )
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|alice"),
        provider="anthropic",
        model_name="claude-sonnet-4-5",
        input_tokens=200,
        output_tokens=75,
        total_cost_usd=2.0,
    )
    await _insert_event(
        created_at=now - timedelta(days=1),
        user_id=canonical_test_user_id("auth0|bob"),
        provider="openai",
        model_name="gpt-5.5",
        total_cost_usd=99.0,
    )
    await _insert_event(
        created_at=now - timedelta(days=40),
        user_id=canonical_test_user_id("auth0|alice"),
        provider="xai",
        model_name="grok-4",
        total_cost_usd=50.0,
    )

    async with authed_client as client:
        r = await client.get(
            "/api/v1/admin/usage/user-breakdown",
            params={"range": "7d", "user_id": canonical_test_user_id("auth0|alice")},
        )

    body = r.json()
    assert r.status_code == 200
    assert body["user_id"] == canonical_test_user_id("auth0|alice")
    assert body["totals"]["cost_usd"] == pytest.approx(3.25)
    assert body["totals"]["requests"] == 2
    assert body["totals"]["input_tokens"] == 300
    assert body["totals"]["output_tokens"] == 125
    _assert_absent(body["totals"], SUMMARY_TOTALS_INTERNAL_FIELDS)
    assert [(row["provider"], row["model"], row["cost_usd"]) for row in body["by_model"]] == [
        ("anthropic", "claude-sonnet-4-5", pytest.approx(2.0)),
        ("openai", "gpt-5.5", pytest.approx(1.25)),
    ]


@pytest.mark.asyncio
async def test_usage_events_csv_export(authed_client):
    await _insert_event(
        user_id=canonical_test_user_id("auth0|alice"), model_name="claude-opus-4-7", total_cost_usd=1.25
    )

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
