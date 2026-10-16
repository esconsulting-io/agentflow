"""Real admin API policy edits and Redis headroom on isolated financial state."""

from contextlib import asynccontextmanager
from decimal import Decimal
import importlib
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.endpoints import budget
from config import settings as config
from framework.budget import funder_runtime
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import ensure_budget_policy_in_session
from framework.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion
from framework.llm import litellm_service as llm
from framework.observability.usage_context import LLMUsageContext
from tests.component.llm.test_litellm_service_core import _local_charge_plan
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_funder_recovery import recovery_stack
from tests.unit.framework.billing.test_provider_dispatch_attempt import _price_snapshot

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def admin_budget_api(monkeypatch):
    """Admin budget API over real Postgres policy storage and Redis admission.

    ``dispatch(max_tokens)`` admits one chat whose ceiling is
    1000 input tokens x $0.25/M + ``max_tokens`` x $2/M.
    """
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, database, context, _, authority):
        monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
        async with database.begin() as conn:
            for table in (BudgetPolicyVersion.__table__, BudgetPolicyActive.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync, checkfirst=True))
            migration = importlib.import_module("migrations.versions.0214_budget_change_audit")

            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()

            await conn.run_sync(upgrade)
        async with sessions() as session:
            await ensure_budget_policy_in_session(
                session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd=Decimal("1000"))
            )
            await session.commit()
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        principal = authenticated_principal_fixture(
            user_id="qa-admin",
            tenant_name="es268-disposable",
            token_scopes=["agentflow:admin"],
            runtime_budget_context=context,
        )
        app = FastAPI()
        app.include_router(budget.router)
        app.dependency_overrides[budget._resolve_scoped_budget_principal] = lambda: principal

        async def dispatch(max_tokens):
            return await llm.arm_provider_dispatch_accounting(
                tenant_id="es268-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                budget_reservations=None,
                price_snapshot=_price_snapshot(),
                charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": max_tokens},
                context=LLMUsageContext(budget_context=context),
            )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
            yield sessions, client, dispatch


async def test_admin_cap_is_stored_and_enforced_exactly_not_rounded_to_cents(monkeypatch):
    """F8: a $1.222 cap was silently stored as $1.22, so a $1.221 call was refused."""
    async with admin_budget_api(monkeypatch) as (sessions, client, dispatch):
        too_fine = await client.put("/admin/budget", json={"tenant_cap_usd": 1.123456789, "reason": "QA"})
        assert too_fine.status_code == 422, too_fine.text
        saved = await client.put("/admin/budget", json={"tenant_cap_usd": 1.222, "reason": "exact cap QA"})
        assert saved.status_code == 200, saved.text
        assert saved.json()["tenant_cap_usd_exact"] == "1.222"
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT cap_usd FROM funder_authorities")) == Decimal("1.222")
        with pytest.raises(llm.BudgetLimitReached):
            await dispatch(611375)  # $1.223 ceiling
        assert await dispatch(610375) is not None  # $1.221 ceiling


async def test_admin_cap_edit_changes_real_admission_and_never_resets_existing_holds(monkeypatch):
    async with admin_budget_api(monkeypatch) as (sessions, client, dispatch):
        lowered = await client.put("/admin/budget", json={"tenant_cap_usd": "0.30", "reason": "near limit QA"})
        assert lowered.status_code == 200, lowered.text
        assert lowered.json()["primary_budget"]["effective_cap_usd"] == 0.30
        assert await dispatch(125000) is not None
        with pytest.raises(llm.BudgetLimitReached):
            await dispatch(125000)
        read = await client.get("/admin/budget")
        assert read.status_code == 200, read.text
        assert read.json()["primary_budget"]["unsettled_reserved_usd"] == 0.25025
        raised = await client.put("/admin/budget", json={"tenant_cap_usd": "0.60", "reason": "raise for QA"})
        assert raised.status_code == 200, raised.text
        assert raised.json()["primary_budget"]["unsettled_reserved_usd"] == 0.25025
        assert await dispatch(125000) is not None
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM budget_change_audit")) == 2
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM funder_policy_changes WHERE applied_at IS NOT NULL"))
                == 2
            )


async def test_unprovisioned_policy_reports_unavailable_without_silent_initialization(monkeypatch):
    async with recovery_stack(monkeypatch) as (_, database, context, _, authority):
        async with database.begin() as conn:
            for table in (BudgetPolicyVersion.__table__, BudgetPolicyActive.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync, checkfirst=True))
            await conn.execute(sa.text("DELETE FROM budget_policy_active"))
            await conn.execute(sa.text("DELETE FROM budget_policy_versions"))
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        principal = authenticated_principal_fixture(
            user_id="qa-admin",
            tenant_name="es268-disposable",
            token_scopes=["agentflow:admin"],
            runtime_budget_context=context,
        )
        app = FastAPI()
        app.include_router(budget.router)
        app.dependency_overrides[budget._resolve_scoped_budget_principal] = lambda: principal
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
            response = await client.get("/admin/budget")
        assert response.status_code == 503, response.text
        assert response.headers["retry-after"] == "30"
        async with database.connect() as conn:
            assert await conn.scalar(sa.text("SELECT count(*) FROM budget_policy_active")) == 0


async def test_enforcement_reconciliation_reports_the_counters_admission_reserves_against(monkeypatch):
    """Audit C5: the admin explanation read the ledger, legacy ``budget_reservation:*`` keys and the legacy
    caps, none of which admission reads, so it disagreed with the funder and user counters that deny chats."""
    from app.endpoints import usage
    from app.middleware.auth0_middleware import get_current_user
    from framework.budget.funder_admission import admit_prepared_attempt
    from framework.budget.funder_delivery import deliver_funder_events
    from framework.budget.user_redis import UserCounter, UserRedisCounter
    from tests.integration.test_durable_attempt_evidence import record
    from tests.integration.test_funder_admission import prepared

    async with recovery_stack(monkeypatch, user_cap=Decimal("7")) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        settled, held = await prepared(context), await prepared(context)
        for attempt in (settled, held):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        await record(settled)
        # Settlement applied the charge itself; the delivery lane has nothing left.
        assert await deliver_funder_events(sessions, authority, tenant_id=settled.tenant_id) == 0
        principal = authenticated_principal_fixture(
            user_id="qa-admin",
            tenant_name="es268-disposable",
            token_scopes=["agentflow:admin"],
            runtime_budget_context=context,
        )
        app = FastAPI()
        app.include_router(usage.router)
        app.dependency_overrides[get_current_user] = lambda: principal
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
            response = await client.get("/admin/usage/enforcement-reconciliation")

        assert response.status_code == 200, response.text
        body = response.json()
        funder = await authority.read(fence)
        _, user_settled, user_reserved = await UserRedisCounter(authority.redis).read(
            UserCounter(fence.shard, fence.period_start, "qa")
        )
        assert (funder.settled_usd, funder.reserved_usd) == (Decimal("0.25"), Decimal("1"))
        assert (user_settled, user_reserved) == (Decimal("0.25"), Decimal("1"))
        row = ("recorded_spend_usd_exact", "reserved_spend_usd_exact", "enforcement_spend_usd_exact", "cap_usd_exact")
        assert [body["tenant"][key] for key in row] == ["0.25", "1", "1.25", "1000"]
        assert [(p["principal_id"], *(p[key] for key in row)) for p in body["principals"]] == [
            ("qa", "0.25", "1", "1.25", "7")
        ]
