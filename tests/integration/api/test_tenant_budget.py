"""Integration tests for the per-tenant LLM budget cap.

Exercises the admin budget API (``GET/PUT /api/v1/admin/budget``) and the
enforcement path that reads the same per-tenant cap
(:func:`framework.llm.litellm_service.check_and_reserve_tenant_capacity`). Runs against
a real tenant Postgres — skipped when ``DATABASE_URL`` is unset.

Coverage:

- GET returns the env fallback when no DB override is set.
- PUT stores a value, GET reflects it, enforcement uses it.
- PUT null clears the override.
- PUT zero / negative → HTTP 400.
- Enforcement: cap=$5 with spend=$5 → ``TenantBudgetExceeded`` carrying
  ``tenant_id``, ``current_spend``, ``limit``, ``period``, and
  ``period_resets_at``; the FastAPI handler maps it to 429 with the
  structured body.
- Cache invalidation: PUT busts the in-process TTL cache so the next
  enforcement check sees the new cap within the same test run.
- Tenant isolation: a PUT on tenant A doesn't change tenant B's cap.

``tenant_config`` is wiped between tests so each case starts from the
seeded NULL row.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from decimal import Decimal
import os

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from config.settings import LLM_BUDGET_PER_TENANT, LLM_BUDGET_PER_USER
from framework.budget.grant_repository import provision_budget_counters_in_session
from framework.budget.identity import BudgetPeriod
from framework.budget.policy_store import get_active_budget_policy_in_session
from framework.budget.providers import tenant_budget_context
from framework.budget.resolution import BudgetAttemptDimensions, resolve_budget_counters
from framework.context.tool_context import current_auth_principal
from framework.database.connection import get_database, set_current_tenant
from framework.llm import litellm_service
from framework.llm.litellm_service import (
    TenantBudgetExceeded,
    UserBudgetExceeded,
    _budget_key,
    _user_budget_key,
    check_and_reserve_tenant_capacity,
)
from framework.services import tenant_config_service, user_budget_service
from framework.services.tenant_config_service import (
    _SINGLETON_ID,
    get_tenant_monthly_budget,
    set_tenant_monthly_budget,
)
from framework.services.user_budget_service import (
    get_user_monthly_budget,
    list_user_monthly_budgets,
    set_user_monthly_budget,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    truncate_exact_usage_events,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
    pytest.mark.skipif(
        not os.getenv("TENANT"),
        reason="Explicit disposable TENANT required because budget config tables are mutated",
    ),
    pytest.mark.skipif(
        os.getenv("TENANT", "").lower() == "syncly" and os.getenv("ALLOW_TENANT_BUDGET_TESTS_ON_SYNCLY") != "1",
        reason="Refusing to mutate budget tables in TENANT=syncly without ALLOW_TENANT_BUDGET_TESTS_ON_SYNCLY=1",
    ),
]

TENANT = os.getenv("TENANT", "")
OTHER_TENANT = "other-tenant"
_CONFIGURED_REDIS_URL = os.getenv("REDIS_URL")


@pytest.fixture(autouse=True)
def _use_real_budget_redis(clean_test_environment, monkeypatch):
    if _CONFIGURED_REDIS_URL:
        monkeypatch.setattr(litellm_service, "REDIS_URL", _CONFIGURED_REDIS_URL)
        monkeypatch.setattr(litellm_service, "_budget_redis", None)
        monkeypatch.setattr(litellm_service, "_budget_redis_checked", False)


@pytest.fixture(autouse=True)
def _tenant_context():
    """Populate the tenant ContextVar for the duration of the test.

    The budget accessors and the tenant_config service both resolve the
    current tenant from this ContextVar; running outside a request means
    we need to set it explicitly.
    """
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _reset_tenant_config():
    """Clear the tenant_config override + invalidate the cache around each test.

    The singleton row is seeded at migration time with NULL; resetting to
    NULL between tests avoids cross-test contamination when a prior test
    sets an override.
    """
    await _reset_budget_row()
    tenant_config_service._cache.clear()
    user_budget_service._cache.clear()
    yield
    await _reset_budget_row()
    tenant_config_service._cache.clear()
    user_budget_service._cache.clear()


@pytest.fixture(autouse=True)
async def _reset_budget_reservations():
    """Reset recorded usage rows and reservation backends so enforcement tests are deterministic."""
    await _clear_budget_state()
    await _clear_usage_rows()
    yield
    await _clear_budget_state()
    await _clear_usage_rows()


async def _reset_budget_row() -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE budget_policy_active SET active_version = 1, lock_version = lock_version + 1, "
                "updated_at = now() WHERE policy_id = 'default'"
            )
        )
        await session.execute(sa.text("DELETE FROM budget_policy_versions WHERE policy_id = 'default' AND version > 1"))
        await session.execute(
            sa.text(
                "UPDATE tenant_config SET monthly_budget_usd = NULL, updated_by_user_id = NULL "
                "WHERE id = CAST(:id AS UUID)"
            ),
            {"id": _SINGLETON_ID},
        )
        await session.execute(sa.text("DELETE FROM user_budget_config"))
        await session.commit()


async def _clear_budget_state() -> None:
    r = litellm_service._get_budget_redis()
    if r is not None:
        for tenant in (TENANT, OTHER_TENANT):
            with contextlib.suppress(Exception):
                await r.delete(_budget_key(tenant))
            with contextlib.suppress(Exception):
                await r.delete(_user_budget_key(tenant, canonical_test_user_id("auth0|alice")))


async def _clear_usage_rows() -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await truncate_exact_usage_events(session)
        await session.execute(sa.text("DELETE FROM persistence_outbox"))
        await session.commit()


async def _insert_usage_event(
    *,
    tenant: str = TENANT,
    user_id: str | None = None,
    total_cost_usd: float,
) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO llm_usage_events (
                    tenant_name, user_id, principal_type, provider, model_name,
                    input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens,
                    input_cost_usd, output_cost_usd, cached_cost_usd, cache_write_cost_usd,
                    total_cost_usd, pricing_version, success, metadata,
                    """
                + CANONICAL_USAGE_COLUMNS_SQL
                + """
                ) VALUES (
                    :tenant_name, :user_id, 'human', 'openai', 'openai/gpt-5.4-mini',
                    1, 1, 0, 0, 0,
                    0, :total_cost_usd, 0, 0,
                    :total_cost_usd, 'test-pricing', true, '{}'::jsonb,
                    """
                + CANONICAL_USAGE_VALUES_SQL
                + """
                )
                """
            ),
            {
                "tenant_name": tenant,
                "user_id": user_id,
                "total_cost_usd": total_cost_usd,
                **canonical_usage_params(
                    tenant_name=tenant,
                    created_at=None,
                    total_cost_usd=total_cost_usd,
                ),
            },
        )
        await session.commit()


@pytest.fixture
def authed_client():
    """AsyncClient with a stubbed Auth0 dependency tied to ``TENANT``.

    Uses the ``dev|local-dev-user`` ID to exercise the development-only admin
    bypass for every admin-gated assertion below.
    """
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="admin@example.com",
        tenant_name=TENANT,
        principal_type="user",
        token_scopes=[],
        raw_token=None,
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def non_admin_client():
    """AsyncClient authenticated as a non-admin user principal."""
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|viewer"),
        email="viewer@example.com",
        tenant_name=TENANT,
        principal_type="user",
        token_scopes=[],
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def machine_client():
    """AsyncClient authenticated as a machine principal — PUT must be rejected."""
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|robot"),
        email="robot@example.com",
        tenant_name=TENANT,
        principal_type="machine",
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------------------
# GET / PUT / validation
# ---------------------------------------------------------------------------


async def test_get_returns_env_fallback_when_no_override(authed_client):
    async with authed_client as client:
        resp = await client.get("/api/v1/admin/budget")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["tenant_cap_usd"] == pytest.approx(LLM_BUDGET_PER_TENANT)
    assert body["period_resets_at"].endswith("Z")


async def test_budget_usage_returns_rollup_contract_and_live_primary_status(authed_client):
    async with authed_client as client:
        resp = await client.get("/api/v1/admin/budget/usage", params={"days": 7})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reporting_only"] is True
    assert body["primary_budget"]["effective_cap_usd"] == pytest.approx(LLM_BUDGET_PER_TENANT)
    assert isinstance(body["rollups"], list)
    assert isinstance(body["lineage"], list)


async def test_budget_response_preserves_exact_spend_alongside_legacy_numbers(authed_client):
    exact_cost = Decimal("0.1234567891234567890123456789")
    context = tenant_budget_context(TENANT)
    period_start = BudgetPeriod.from_instant(datetime.now(timezone.utc)).period_start
    counter_key: str | None = None
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            active = await get_active_budget_policy_in_session(session, policy_id="default")
            specs = resolve_budget_counters(
                budget_context=context,
                policy=active.document.model_copy(update={"user_budget_enabled": False}),
                reservation_usd=Decimal("1"),
                attempt_dimensions=BudgetAttemptDimensions(),
            )
            counter_key = specs[0].counter_key
            await provision_budget_counters_in_session(
                session,
                period_start=period_start,
                budget_context=context,
                counter_specs=specs,
                policy_id=active.policy_id,
                policy_version=active.version,
                policy_digest=active.digest,
            )
            await session.execute(
                sa.text(
                    "UPDATE budget_monthly_balances SET committed_cost_usd = :exact_cost "
                    "WHERE period_start = :period_start AND counter_key = :counter_key"
                ),
                {"exact_cost": exact_cost, "period_start": period_start, "counter_key": counter_key},
            )
            await session.commit()

        async with authed_client as client:
            response = await client.get("/api/v1/admin/budget")

        assert response.status_code == 200, response.text
        primary = response.json()["primary_budget"]
        assert isinstance(primary["committed_cost_usd"], float)
        assert primary["committed_cost_usd_exact"] == str(exact_cost)
        assert f'"committed_cost_usd_exact":"{exact_cost}"' in response.text
    finally:
        if counter_key is not None:
            db = await get_database()
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text(
                        "DELETE FROM budget_monthly_balances "
                        "WHERE period_start = :period_start AND counter_key = :counter_key"
                    ),
                    {"period_start": period_start, "counter_key": counter_key},
                )
                await session.commit()


async def test_put_sets_value_and_get_reflects(authed_client):
    async with authed_client as client:
        put_resp = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 42.5})
        assert put_resp.status_code == 200, put_resp.text
        assert put_resp.json()["tenant_cap_usd"] == pytest.approx(42.5)

        get_resp = await client.get("/api/v1/admin/budget")
    assert get_resp.status_code == 200
    assert get_resp.json()["tenant_cap_usd"] == pytest.approx(42.5)


async def test_lowering_cap_below_authorized_cost_reports_immediate_hard_stop(authed_client):
    context = tenant_budget_context(TENANT)
    period_start = BudgetPeriod.from_instant(datetime.now(timezone.utc)).period_start
    counter_key: str | None = None
    try:
        async with authed_client as client:
            seeded = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 100.0})
            assert seeded.status_code == 200, seeded.text

            db = await get_database()
            async with db.async_session_factory() as session:
                active = await get_active_budget_policy_in_session(session, policy_id="default")
                specs = resolve_budget_counters(
                    budget_context=context,
                    policy=active.document.model_copy(update={"user_budget_enabled": False}),
                    reservation_usd=Decimal("1"),
                    attempt_dimensions=BudgetAttemptDimensions(),
                )
                counter_key = specs[0].counter_key
                await provision_budget_counters_in_session(
                    session,
                    period_start=period_start,
                    budget_context=context,
                    counter_specs=specs,
                    policy_id=active.policy_id,
                    policy_version=active.version,
                    policy_digest=active.digest,
                )
                await session.execute(
                    sa.text(
                        "UPDATE budget_monthly_balances SET committed_cost_usd = 75 "
                        "WHERE period_start = :period_start AND counter_key = :counter_key"
                    ),
                    {"period_start": period_start, "counter_key": counter_key},
                )
                await session.commit()

            lowered = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 50.0})

        assert lowered.status_code == 200, lowered.text
        primary = lowered.json()["primary_budget"]
        assert primary["effective_cap_usd"] == pytest.approx(50.0)
        assert primary["authorized_monthly_cost_usd"] == pytest.approx(75.0)
        assert primary["remaining_usd"] == 0
        assert primary["over_limit"] is True
    finally:
        if counter_key is not None:
            db = await get_database()
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text(
                        "DELETE FROM budget_monthly_balances "
                        "WHERE period_start = :period_start AND counter_key = :counter_key"
                    ),
                    {"period_start": period_start, "counter_key": counter_key},
                )
                await session.commit()


async def test_put_rounds_budget_values_consistently(authed_client):
    async with authed_client as client:
        tenant_put = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 12.345})
        user_put = await client.put(
            "/api/v1/admin/budget/users",
            json={"user_id": canonical_test_user_id("auth0|alice"), "user_cap_usd": 12.345},
        )
        tenant_get = await client.get("/api/v1/admin/budget")
        user_get = await client.get(
            "/api/v1/admin/budget/users", params={"user_id": canonical_test_user_id("auth0|alice")}
        )

    assert tenant_put.status_code == 200, tenant_put.text
    assert user_put.status_code == 200, user_put.text
    assert tenant_put.json()["tenant_cap_usd"] == pytest.approx(12.35)
    assert user_put.json()["user_cap_usd"] == pytest.approx(12.35)
    assert tenant_get.json()["tenant_cap_usd"] == pytest.approx(12.35)
    assert user_get.json()["users"][0]["user_cap_usd"] == pytest.approx(12.35)
    assert await get_user_monthly_budget(canonical_test_user_id("auth0|alice")) == pytest.approx(12.35)


async def test_put_null_clears_override(authed_client):
    async with authed_client as client:
        seeded = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 25.0})
        assert seeded.status_code == 200, seeded.text
        resp = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": None})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["tenant_cap_usd"] == pytest.approx(LLM_BUDGET_PER_TENANT)


@pytest.mark.parametrize("bad_value", [0, 0.0, 0.001, -1, -0.01])
async def test_put_invalid_precision_or_non_positive_is_400(authed_client, bad_value):
    async with authed_client as client:
        resp = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": bad_value})
    assert resp.status_code == 400, resp.text


async def test_put_machine_principal_is_403(machine_client):
    async with machine_client as client:
        resp = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 50.0})
    assert resp.status_code == 403, resp.text


async def test_non_admin_user_is_403(non_admin_client):
    async with non_admin_client as client:
        get_resp = await client.get("/api/v1/admin/budget")
        put_resp = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 50.0})
        user_resp = await client.put(
            "/api/v1/admin/budget/users",
            json={"user_id": canonical_test_user_id("auth0|alice"), "user_cap_usd": 12.0},
        )

    assert get_resp.status_code == 403, get_resp.text
    assert put_resp.status_code == 403, put_resp.text
    assert user_resp.status_code == 403, user_resp.text


async def test_list_user_budgets_returns_requested_users_with_defaults(authed_client):
    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 25.0, updated_by=canonical_test_user_id("auth0|admin")
    )
    async with authed_client as client:
        resp = await client.get(
            "/api/v1/admin/budget/users",
            params=[
                ("user_id", canonical_test_user_id("auth0|alice")),
                ("user_id", canonical_test_user_id("auth0|bob")),
            ],
        )
    assert resp.status_code == 200, resp.text
    rows = {row["user_id"]: row for row in resp.json()["users"]}
    assert rows[canonical_test_user_id("auth0|alice")]["user_cap_usd"] == pytest.approx(25.0)
    assert rows[canonical_test_user_id("auth0|alice")]["tenant_cap_usd"] == pytest.approx(LLM_BUDGET_PER_TENANT)
    assert rows[canonical_test_user_id("auth0|bob")]["user_cap_usd"] == pytest.approx(LLM_BUDGET_PER_USER)
    assert rows[canonical_test_user_id("auth0|bob")]["tenant_cap_usd"] == pytest.approx(LLM_BUDGET_PER_TENANT)


async def test_user_budget_and_tenant_cap_are_reported_separately(authed_client):
    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 25.0, updated_by=canonical_test_user_id("auth0|admin")
    )

    async with authed_client as client:
        updated = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 10.0})
        assert updated.status_code == 200, updated.text
        resp = await client.get(
            "/api/v1/admin/budget/users",
            params=[
                ("user_id", canonical_test_user_id("auth0|alice")),
                ("user_id", canonical_test_user_id("auth0|bob")),
            ],
        )

    assert resp.status_code == 200, resp.text
    rows = {row["user_id"]: row for row in resp.json()["users"]}
    assert rows[canonical_test_user_id("auth0|alice")]["user_cap_usd"] == pytest.approx(25.0)
    assert rows[canonical_test_user_id("auth0|alice")]["tenant_cap_usd"] == pytest.approx(10.0)
    assert rows[canonical_test_user_id("auth0|bob")]["user_cap_usd"] == pytest.approx(LLM_BUDGET_PER_USER)
    assert rows[canonical_test_user_id("auth0|bob")]["tenant_cap_usd"] == pytest.approx(10.0)


async def test_put_user_budget_sets_value_and_get_reflects(authed_client):
    async with authed_client as client:
        put_resp = await client.put(
            "/api/v1/admin/budget/users",
            json={"user_id": canonical_test_user_id("auth0|alice"), "user_cap_usd": 12.5},
        )
        assert put_resp.status_code == 200, put_resp.text
        assert put_resp.json()["user_cap_usd"] == pytest.approx(12.5)

        get_resp = await client.get(
            "/api/v1/admin/budget/users", params={"user_id": canonical_test_user_id("auth0|alice")}
        )
    assert get_resp.status_code == 200
    assert get_resp.json()["users"][0]["user_cap_usd"] == pytest.approx(12.5)
    assert await get_user_monthly_budget(canonical_test_user_id("auth0|alice")) == pytest.approx(12.5)


@pytest.mark.parametrize("bad_value", [0, 0.001, -0.01])
async def test_put_user_budget_invalid_precision_or_non_positive_is_400(authed_client, bad_value):
    async with authed_client as client:
        resp = await client.put(
            "/api/v1/admin/budget/users",
            json={"user_id": canonical_test_user_id("auth0|alice"), "user_cap_usd": bad_value},
        )
    assert resp.status_code == 400, resp.text


async def test_list_user_budgets_blank_user_id_is_400(authed_client):
    async with authed_client as client:
        resp = await client.get("/api/v1/admin/budget/users", params={"user_id": "   "})
    assert resp.status_code == 400, resp.text


async def test_query_user_budgets_accepts_body_for_large_user_sets(authed_client):
    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 25.0, updated_by=canonical_test_user_id("auth0|admin")
    )

    async with authed_client as client:
        resp = await client.post(
            "/api/v1/admin/budget/users/query",
            json={"user_ids": [canonical_test_user_id("auth0|alice"), canonical_test_user_id("auth0|bob")]},
        )

    assert resp.status_code == 200, resp.text
    rows = {row["user_id"]: row for row in resp.json()["users"]}
    assert rows[canonical_test_user_id("auth0|alice")]["user_cap_usd"] == pytest.approx(25.0)
    assert rows[canonical_test_user_id("auth0|bob")]["user_cap_usd"] == pytest.approx(LLM_BUDGET_PER_USER)


async def test_put_user_budget_null_deletes_override_row(authed_client):
    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 25.0, updated_by=canonical_test_user_id("auth0|admin")
    )

    async with authed_client as client:
        resp = await client.put(
            "/api/v1/admin/budget/users",
            json={"user_id": canonical_test_user_id("auth0|alice"), "user_cap_usd": None},
        )
        assert resp.status_code == 200, resp.text
        get_resp = await client.get("/api/v1/admin/budget/users")

    assert resp.json()["user_cap_usd"] == pytest.approx(LLM_BUDGET_PER_USER)
    assert get_resp.status_code == 200
    assert get_resp.json()["users"] == []


async def test_list_user_budgets_without_filter_is_capped():
    for index in range(3):
        await set_user_monthly_budget(
            f"auth0|user-{index}", 10.0 + index, updated_by=canonical_test_user_id("auth0|admin")
        )

    values = await list_user_monthly_budgets(limit=2)

    assert len(values) == 2


# ---------------------------------------------------------------------------
# Enforcement — the test that was missing
# ---------------------------------------------------------------------------


async def test_enforcement_raises_tenant_budget_exceeded():
    """Cap=$5, recorded spend=$5 means next check raises with the structured payload."""
    await set_tenant_monthly_budget(5.0, updated_by=canonical_test_user_id("auth0|admin"))
    await _insert_usage_event(total_cost_usd=5.0)

    with pytest.raises(TenantBudgetExceeded) as exc_info:
        await check_and_reserve_tenant_capacity(TENANT)

    exc = exc_info.value
    assert exc.tenant_id == TENANT
    assert exc.current_spend == pytest.approx(5.0)
    assert exc.limit == pytest.approx(5.0)
    assert exc.period == "month"
    assert exc.period_resets_at is not None
    # Reset is always the first instant of some future month, UTC-aligned.
    assert exc.period_resets_at.day == 1
    assert exc.period_resets_at.hour == 0
    assert exc.period_resets_at.tzinfo is not None


async def test_enforcement_raises_user_budget_exceeded():
    """User cap=$3, recorded user spend=$3 means next check raises before provider call."""
    await set_tenant_monthly_budget(100.0, updated_by=canonical_test_user_id("auth0|admin"))
    await set_user_monthly_budget(
        canonical_test_user_id("auth0|alice"), 3.0, updated_by=canonical_test_user_id("auth0|admin")
    )
    await _insert_usage_event(user_id=canonical_test_user_id("auth0|alice"), total_cost_usd=3.0)

    token = current_auth_principal.set(
        authenticated_principal_fixture(user_id=canonical_test_user_id("auth0|alice"), tenant_name=TENANT)
    )
    try:
        with pytest.raises(UserBudgetExceeded) as exc_info:
            await check_and_reserve_tenant_capacity(TENANT)
    finally:
        current_auth_principal.reset(token)

    exc = exc_info.value
    assert exc.tenant_id == TENANT
    assert exc.user_id == canonical_test_user_id("auth0|alice")
    assert exc.current_spend == pytest.approx(3.0)
    assert exc.limit == pytest.approx(3.0)


async def test_tenant_budget_context_mismatch_enforces_configured_cap():
    """A tenant ContextVar mismatch should still enforce the requested tenant's configured cap."""
    await set_tenant_monthly_budget(5.0, updated_by=canonical_test_user_id("auth0|admin"))
    await _insert_usage_event(total_cost_usd=5.0)

    set_current_tenant(OTHER_TENANT)
    try:
        with pytest.raises(TenantBudgetExceeded) as exc_info:
            await check_and_reserve_tenant_capacity(TENANT)
    finally:
        set_current_tenant(TENANT)

    assert exc_info.value.tenant_id == TENANT
    assert exc_info.value.limit == pytest.approx(5.0)


async def test_enforcement_via_http_returns_structured_429(authed_client):
    """End-to-end: hit a route that triggers the budget check and assert the 429 shape.

    We invoke the exception handler directly by raising inside a test
    route override — the admin budget endpoints don't call
    ``check_and_reserve_tenant_capacity`` themselves, so piggybacking on them wouldn't
    exercise the handler.
    """
    from fastapi import APIRouter

    probe = APIRouter()

    @probe.get("/_test/budget-probe")
    async def _probe() -> dict[str, str]:  # pragma: no cover — purpose is to raise
        await check_and_reserve_tenant_capacity(TENANT)
        return {"ok": "true"}

    original_route_count = len(app.router.routes)
    app.include_router(probe)
    try:
        await set_tenant_monthly_budget(5.0, updated_by=canonical_test_user_id("auth0|admin"))
        await _insert_usage_event(total_cost_usd=5.0)
        async with authed_client as client:
            resp = await client.get("/_test/budget-probe")
    finally:
        del app.router.routes[original_route_count:]

    assert resp.status_code == 429, resp.text
    body = resp.json()
    assert body["error"] == "tenant_budget_exceeded"
    assert body["current_spend_usd"] == pytest.approx(5.0)
    assert body["tenant_cap_usd"] == pytest.approx(5.0)
    assert body["period"] == "month"
    assert body["period_resets_at"].endswith("Z")
    assert "message" in body and body["message"]
    # Retry-After must be a positive integer (seconds until reset).
    retry_after = resp.headers.get("retry-after")
    assert retry_after is not None
    assert int(retry_after) >= 1


# ---------------------------------------------------------------------------
# Cache invalidation
# ---------------------------------------------------------------------------


async def test_put_busts_cache_so_new_cap_is_live_immediately():
    """After a PUT, the very next :func:`check_and_reserve_tenant_capacity` must use the new cap."""
    await set_tenant_monthly_budget(100.0, updated_by=canonical_test_user_id("auth0|admin"))
    # Prime the cache with the current value.
    assert await get_tenant_monthly_budget() == pytest.approx(100.0)

    # Now lower the cap to $5 and record $5 of durable spend.
    await set_tenant_monthly_budget(5.0, updated_by=canonical_test_user_id("auth0|admin"))
    await _insert_usage_event(total_cost_usd=5.0)

    # If the cache wasn't busted, check_and_reserve_tenant_capacity would still see $100
    # and let the call through. It should see $5 and raise.
    with pytest.raises(TenantBudgetExceeded):
        await check_and_reserve_tenant_capacity(TENANT)


# ---------------------------------------------------------------------------
# Tenant isolation
# ---------------------------------------------------------------------------


async def test_tenant_isolation_put_on_a_does_not_affect_b_cache():
    """Setting tenant A's cap doesn't change tenant B's cached effective cap.

    Per-tenant isolation is architecturally enforced by the database-per-
    tenant model — the ``tenant_config`` row lives in tenant A's DB and
    can't physically leak into tenant B's DB. What we CAN test here
    without provisioning a second real Postgres is that the in-process
    TTL cache is keyed by tenant name, so a write in tenant A's context
    doesn't evict or corrupt tenant B's cached value.
    """
    # Seed tenant A's cache with a cap.
    await set_tenant_monthly_budget(5.0, updated_by=canonical_test_user_id("auth0|admin"))
    assert await get_tenant_monthly_budget() == pytest.approx(5.0)
    assert TENANT in tenant_config_service._cache

    # Populate a hand-set entry for tenant B directly in the cache —
    # simulates tenant B having previously read its own (different) value
    # without needing to hit a second DB.
    tenant_config_service._cache.set(OTHER_TENANT, 999.0)

    # Another write on tenant A busts tenant A's cache entry only.
    await set_tenant_monthly_budget(10.0, updated_by=canonical_test_user_id("auth0|admin"))
    assert TENANT not in tenant_config_service._cache, "tenant A's cache should be busted on PUT"
    assert tenant_config_service._cache.get(OTHER_TENANT) == 999.0, (
        "tenant B's cache entry must survive a PUT against tenant A"
    )
