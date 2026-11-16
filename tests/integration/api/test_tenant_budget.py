"""Admin budget API against isolated PostgreSQL and real Redis admission.

Covers cap edits, exact live spend, outstanding holds, validation, authorization,
and retained user-cap configuration. Provider dispatch/denial is covered by
test_funder_dispatch_wiring.py and test_funder_budget_api.py, not the retired
tenant preflight helper. Every test owns a fresh schema and financial state.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import importlib
import os
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from config import settings as config
from config.settings import LLM_BUDGET_PER_TENANT, LLM_BUDGET_PER_USER
from framework.budget import funder_runtime
from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.funder_authority import FunderFence, FunderRedisAuthority
from framework.budget.funder_rebuild import initialize_funder
from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import (
    append_budget_policy_version_in_session,
    ensure_budget_policy_in_session,
    get_active_budget_policy_in_session,
)
from framework.database import connection
from framework.database.connection import get_database, set_current_tenant
from framework.database.migration_models import (
    BudgetPolicyActive,
    BudgetPolicyVersion,
    TenantConfigModel,
    TenantMonthSpend,
    UserBudgetConfig,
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
from tests.integration.test_durable_attempt_evidence import isolated_attempts

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "")
OTHER_TENANT = "other-tenant"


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
async def _isolated_budget_database(monkeypatch, clean_test_environment, _tenant_context):
    from types import SimpleNamespace

    async with isolated_attempts(monkeypatch) as (sessions, engine):
        async with engine.begin() as conn:
            # Replace the helper's minimal cap table with the full API model.
            await conn.run_sync(TenantConfigModel.__table__.drop)
            for table in (
                BudgetPolicyVersion.__table__,
                BudgetPolicyActive.__table__,
                TenantConfigModel.__table__,
                TenantMonthSpend.__table__,
                UserBudgetConfig.__table__,
            ):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
            for revision in ("0214_budget_change_audit",):
                migration = importlib.import_module(f"migrations.versions.{revision}")

                def upgrade(sync, migration=migration):
                    with Operations.context(MigrationContext.configure(sync)):
                        migration.upgrade()

                await conn.run_sync(upgrade)
        async with sessions() as session:
            await ensure_budget_policy_in_session(
                session,
                policy_id="default",
                default_document=BudgetPolicyDocument(
                    monthly_cap_usd=str(LLM_BUDGET_PER_TENANT),
                    user_budget_enabled=True,
                    user_monthly_cap_usd=str(LLM_BUDGET_PER_USER),
                ),
            )
            session.add(TenantConfigModel(id=_SINGLETON_ID))
            await session.commit()
        original = connection._tenant_database_registry.get_or_create

        async def database(tenant):
            if tenant == TENANT:
                return SimpleNamespace(async_session_factory=sessions)
            return await original(tenant)

        monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", database)
        async with connection.tenant_context(TENANT):
            yield


@pytest.fixture(autouse=True)
async def _reset_tenant_config(_isolated_budget_database):
    """Invalidate service caches around each test's independently seeded schema."""
    tenant_config_service._cache.clear()
    user_budget_service._cache.clear()
    yield
    tenant_config_service._cache.clear()
    user_budget_service._cache.clear()


@pytest.fixture
async def enrolled_budget(_reset_tenant_config, _tenant_context, monkeypatch):
    """Own a fresh authority; never borrow an existing tenant's financial state."""
    context = BudgetContext(
        provider="default",
        funder_subject=BudgetSubject(provider="default", subject_type="tenant", subject_id=uuid.uuid4().hex),
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        active = await get_active_budget_policy_in_session(session, policy_id="default")
        active = await append_budget_policy_version_in_session(
            session,
            policy_id="default",
            document=active.document.model_copy(update={"user_budget_enabled": False}),
            expected_lock_version=active.lock_version,
            updated_by_user_id="test-admin",
        )
        await session.commit()
    fence = FunderFence(
        TenantShardIdentity.from_tenant_database(environment=config.settings.ENVIRONMENT, tenant_database=TENANT),
        canonical_budget_subject_key(context),
        datetime.now(timezone.utc).date().replace(day=1),
        uuid.uuid4(),
        active.digest,
        active.document.monthly_cap_usd,
    )
    async with FunderRedisAuthority.connect(os.environ["BUDGET_TEST_REDIS_URL"]) as authority:
        await initialize_funder(
            db.async_session_factory, authority, fence, actor="test-admin", reason="isolated API test"
        )
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        try:
            yield context, fence, authority
        finally:
            # Immutable financial/audit rows are removed only with this test's schema.
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


@pytest.fixture
def authed_client(enrolled_budget):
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
        runtime_budget_context=enrolled_budget[0],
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


async def test_budget_response_preserves_exact_redis_spend(authed_client, enrolled_budget):
    _, fence, authority = enrolled_budget
    exact_cost = Decimal("0.12345678")
    attempt_id = uuid.uuid4()
    await authority.reserve(fence, attempt_id, "a" * 64, Decimal("1"))
    await authority.settle(fence, attempt_id, "a" * 64, "b" * 64, exact_cost)

    async with authed_client as client:
        response = await client.get("/api/v1/admin/budget")
    assert response.status_code == 200, response.text
    primary = response.json()["primary_budget"]
    assert primary["committed_cost_usd"] == pytest.approx(float(exact_cost))
    assert primary["committed_cost_usd_exact"] == str(exact_cost)
    assert primary["unsettled_reserved_usd"] == 0


async def test_put_sets_value_and_get_reflects(authed_client):
    async with authed_client as client:
        put_resp = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 42.5})
        assert put_resp.status_code == 200, put_resp.text
        assert put_resp.json()["tenant_cap_usd"] == pytest.approx(42.5)

        get_resp = await client.get("/api/v1/admin/budget")
    assert get_resp.status_code == 200
    assert get_resp.json()["tenant_cap_usd"] == pytest.approx(42.5)


async def test_lowering_cap_below_authorized_cost_reports_immediate_hard_stop(authed_client, enrolled_budget):
    context, _, authority = enrolled_budget
    async with authed_client as client:
        seeded = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 100.0})
        assert seeded.status_code == 200, seeded.text
        db = await get_database()
        fence = await funder_runtime.load_runtime_fence(
            db.async_session_factory, context=context, instant=datetime.now(timezone.utc)
        )
        await authority.reserve(fence, uuid.uuid4(), "a" * 64, Decimal("75"))
        lowered = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 50.0})

    assert lowered.status_code == 200, lowered.text
    primary = lowered.json()["primary_budget"]
    assert primary["effective_cap_usd"] == 50.0
    assert primary["authorized_monthly_cost_usd"] == 75.0
    assert primary["unsettled_reserved_usd"] == 75.0
    assert primary["remaining_usd"] == 0
    assert primary["over_limit"] is True


async def test_put_stores_caps_exactly_to_their_stored_precision(authed_client):
    """F8: caps were silently rounded to cents; the tenant cap now keeps eight places, user caps two."""
    alice = canonical_test_user_id("auth0|alice")
    async with authed_client as client:
        tenant_put = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 12.345})
        tenant_get = await client.get("/api/v1/admin/budget")
        user_too_fine = await client.put("/api/v1/admin/budget/users", json={"user_id": alice, "user_cap_usd": 12.345})
        user_put = await client.put("/api/v1/admin/budget/users", json={"user_id": alice, "user_cap_usd": 12.34})

    assert tenant_put.status_code == 200, tenant_put.text
    assert tenant_get.json()["tenant_cap_usd_exact"] == "12.345"
    assert tenant_get.json()["monthly_budget_usd_exact"] == "12.345"
    assert tenant_put.json()["monthly_budget_usd"] == 12.345
    assert user_too_fine.status_code == 422, user_too_fine.text
    assert user_put.status_code == 200, user_put.text
    assert user_put.json()["monthly_budget_usd"] == 12.34
    assert user_put.json()["monthly_budget_usd_exact"] == "12.34"
    assert await get_user_monthly_budget(alice) == pytest.approx(12.34)


async def test_put_null_clears_override(authed_client):
    async with authed_client as client:
        seeded = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": 25.0})
        assert seeded.status_code == 200, seeded.text
        resp = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": None})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["tenant_cap_usd"] == pytest.approx(LLM_BUDGET_PER_TENANT)


@pytest.mark.parametrize("bad_value", [0, 0.0, 0.000000001, -1, "twelve"])
async def test_put_invalid_precision_or_non_positive_is_422(authed_client, bad_value):
    async with authed_client as client:
        resp = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": bad_value})
    assert resp.status_code == 422, resp.text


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
async def test_put_user_budget_invalid_precision_or_non_positive_is_422(authed_client, bad_value):
    async with authed_client as client:
        resp = await client.put(
            "/api/v1/admin/budget/users",
            json={"user_id": canonical_test_user_id("auth0|alice"), "user_cap_usd": bad_value},
        )
    assert resp.status_code == 422, resp.text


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


# Dispatch denial, tenant isolation and cap-change admission are exercised at
# the real provider boundary in test_funder_dispatch_wiring.py and
# test_funder_budget_api.py. The retired preflight helper is not that boundary.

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


async def test_saved_tenant_intent_distinguishes_explicit_default_from_clear(authed_client):
    async with authed_client as client:
        initial = await client.get("/api/v1/admin/budget")
        assert initial.status_code == 200, initial.text
        assert initial.json()["monthly_budget_usd"] is None
        explicit = await client.put(
            "/api/v1/admin/budget",
            json={
                "tenant_cap_usd": LLM_BUDGET_PER_TENANT,
                "expected_lock_version": initial.json()["policy_lock_version"],
            },
        )
        assert explicit.status_code == 200, explicit.text
        assert explicit.json()["monthly_budget_usd"] == LLM_BUDGET_PER_TENANT
        assert explicit.json()["policy_lock_version"] == initial.json()["policy_lock_version"] + 1
        unchanged = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": LLM_BUDGET_PER_TENANT})
        assert unchanged.status_code == 200, unchanged.text
        assert unchanged.json()["policy_lock_version"] == explicit.json()["policy_lock_version"]
        stale = await client.put(
            "/api/v1/admin/budget",
            json={"tenant_cap_usd": 25, "expected_lock_version": initial.json()["policy_lock_version"]},
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "Budget policy changed; reload before saving"
        for enabled in (True, False):
            unrelated = await client.put("/api/v1/admin/budget", json={"user_budget_enabled": enabled})
            assert unrelated.status_code == 200, unrelated.text
            assert unrelated.json()["monthly_budget_usd"] == LLM_BUDGET_PER_TENANT

    # A new HTTP client and database session must recover persisted intent.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        reloaded = await client.get("/api/v1/admin/budget")
        assert reloaded.status_code == 200, reloaded.text
        assert reloaded.json()["monthly_budget_usd"] == LLM_BUDGET_PER_TENANT
        cleared = await client.put(
            "/api/v1/admin/budget",
            json={"tenant_cap_usd": None, "expected_lock_version": reloaded.json()["policy_lock_version"]},
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["monthly_budget_usd"] is None
        assert cleared.json()["monthly_budget_usd_exact"] is None
        assert cleared.json()["policy_lock_version"] == reloaded.json()["policy_lock_version"] + 1
        saved = await client.get("/api/v1/admin/budget")
        assert saved.status_code == 200, saved.text
        assert saved.json()["monthly_budget_usd"] is None
        assert saved.json()["tenant_cap_usd"] == LLM_BUDGET_PER_TENANT
        assert saved.json()["primary_budget"]["effective_cap_usd"] == LLM_BUDGET_PER_TENANT
        assert saved.json()["policy_digest"] == initial.json()["policy_digest"]


async def test_cap_intent_migration_preserves_policy_and_unknown_stays_read_only(authed_client):
    migration = importlib.import_module("migrations.versions.0346_budget_cap_intent")
    db = await get_database()
    async with db.async_session_factory() as session:
        before = (
            (
                await session.execute(
                    sa.text(
                        "SELECT policy_id, version, policy_document, policy_digest "
                        "FROM budget_policy_versions ORDER BY 1,2"
                    )
                )
            )
            .mappings()
            .all()
        )

        def round_trip(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                migration.upgrade()

        await (await session.connection()).run_sync(round_trip)
        await session.commit()
    async with db.async_session_factory() as session:
        await ensure_budget_policy_in_session(
            session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd="1")
        )
        await session.commit()
    async with authed_client as client:
        unknown = await client.get("/api/v1/admin/budget")
        assert unknown.status_code == 200, unknown.text
        assert "monthly_budget_usd" not in unknown.json()
        assert "monthly_budget_usd_exact" not in unknown.json()
        assert unknown.json()["tenant_cap_usd"] == LLM_BUDGET_PER_TENANT
        async with db.async_session_factory() as session:
            after = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT policy_id, version, policy_document, policy_digest "
                            "FROM budget_policy_versions ORDER BY 1,2"
                        )
                    )
                )
                .mappings()
                .all()
            )
            assert after == before
            assert (
                await session.scalar(sa.text("SELECT bool_or(cap_override_known) FROM budget_policy_versions")) is False
            )
        established = await client.put("/api/v1/admin/budget", json={"tenant_cap_usd": None})
        assert established.status_code == 200, established.text
        readback = await client.get("/api/v1/admin/budget")
        assert readback.status_code == 200, readback.text
        assert readback.json()["monthly_budget_usd"] is None
        assert readback.json()["policy_lock_version"] == unknown.json()["policy_lock_version"] + 1


async def test_saved_user_intent_survives_default_equality_and_clear_query(authed_client):
    user_id = canonical_test_user_id("auth0|alice")
    async with authed_client as client:
        explicit = await client.put(
            "/api/v1/admin/budget/users", json={"user_id": user_id, "user_cap_usd": LLM_BUDGET_PER_USER}
        )
        assert explicit.status_code == 200, explicit.text
        assert explicit.json()["monthly_budget_usd"] == LLM_BUDGET_PER_USER
        query = await client.post("/api/v1/admin/budget/users/query", json={"user_ids": [user_id], "limit": 1})
        assert query.status_code == 200, query.text
        assert query.json()["users"][0]["user_id"] == user_id
        assert query.json()["users"][0]["monthly_budget_usd"] == LLM_BUDGET_PER_USER
        cleared = await client.put("/api/v1/admin/budget/users", json={"user_id": user_id, "user_cap_usd": None})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["monthly_budget_usd"] is None
        assert cleared.json()["user_cap_usd"] == LLM_BUDGET_PER_USER

    user_budget_service.invalidate_user_budget_cache(user_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        query = await client.post("/api/v1/admin/budget/users/query", json={"user_ids": [user_id], "limit": 1})
        assert query.status_code == 200, query.text
        assert query.json()["users"][0]["user_id"] == user_id
        assert query.json()["users"][0]["monthly_budget_usd"] is None
        assert query.json()["users"][0]["monthly_budget_usd_exact"] is None
        assert query.json()["users"][0]["user_cap_usd"] == LLM_BUDGET_PER_USER
        stored = await client.get("/api/v1/admin/budget/users")
        assert stored.status_code == 200, stored.text
        assert stored.json()["users"] == []


async def test_tenant_service_keeps_stored_precision_and_clear_intent(authed_client):
    stored = await set_tenant_monthly_budget(12.345, updated_by=canonical_test_user_id("auth0|admin"))
    assert stored == 12.35
    async with authed_client as client:
        prepared = await client.post("/api/v1/admin/budget/prepare")
        assert prepared.status_code == 200, prepared.text
        read = await client.get("/api/v1/admin/budget")
        assert read.status_code == 200, read.text
        assert read.json()["tenant_cap_usd"] == stored
        assert read.json()["monthly_budget_usd"] == stored
        assert read.json()["monthly_budget_usd_exact"] == "12.35"
        assert await set_tenant_monthly_budget(None, updated_by=canonical_test_user_id("auth0|admin")) is None
        prepared = await client.post("/api/v1/admin/budget/prepare")
        assert prepared.status_code == 200, prepared.text
        cleared = await client.get("/api/v1/admin/budget")
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["monthly_budget_usd"] is None
        assert cleared.json()["tenant_cap_usd"] == LLM_BUDGET_PER_TENANT
