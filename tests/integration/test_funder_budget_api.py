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

from agentflow_core.app.endpoints import budget
from agentflow_core.budget import funder_runtime
from agentflow_core.budget.errors import BudgetLimitReached
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_store import ensure_budget_policy_in_session
from agentflow_core.config import settings as config
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion
from agentflow_core.llm.billing import dispatch_admission
from agentflow_core.llm.providers import litellm_transport
from tests.component.llm.test_litellm_service_core import _local_charge_plan
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.provider_prices import captured_chat_price_snapshot
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def admin_budget_api(monkeypatch):
    """Admin budget API over real Postgres policy storage and Redis admission.

    ``dispatch(max_tokens)`` admits one chat whose ceiling is
    1000 input tokens x $0.25/M + ``max_tokens`` x $2/M.
    """
    async with recovery_stack(monkeypatch) as (sessions, database, context, _, authority):
        monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
        async with database.begin() as conn:
            for table in (BudgetPolicyVersion.__table__, BudgetPolicyActive.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync, checkfirst=True))
            migration = importlib.import_module("agentflow_core.migrations.versions.0214_budget_change_audit")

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
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        principal = authenticated_principal_fixture(
            user_id="qa-admin",
            tenant_name="budget-disposable",
            token_scopes=["agentflow:admin"],
            runtime_budget_context=context,
        )
        app = FastAPI()
        app.include_router(budget.router)
        app.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: principal

        async def dispatch(max_tokens):
            return await dispatch_admission.arm_provider_dispatch_accounting(
                tenant_id="budget-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                price_snapshot=captured_chat_price_snapshot(),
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
        with pytest.raises(BudgetLimitReached):
            await dispatch(611375)  # $1.223 ceiling
        assert await dispatch(610375) is not None  # $1.221 ceiling


async def test_admin_cap_edit_changes_real_admission_and_never_resets_existing_holds(monkeypatch):
    async with admin_budget_api(monkeypatch) as (sessions, client, dispatch):
        lowered = await client.put("/admin/budget", json={"tenant_cap_usd": "0.30", "reason": "near limit QA"})
        assert lowered.status_code == 200, lowered.text
        assert lowered.json()["primary_budget"]["effective_cap_usd"] == 0.30
        assert await dispatch(125000) is not None
        with pytest.raises(BudgetLimitReached):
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
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        principal = authenticated_principal_fixture(
            user_id="qa-admin",
            tenant_name="budget-disposable",
            token_scopes=["agentflow:admin"],
            runtime_budget_context=context,
        )
        app = FastAPI()
        app.include_router(budget.router)
        app.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: principal
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
            response = await client.get("/admin/budget")
        assert response.status_code == 503, response.text
        assert response.headers["retry-after"] == "30"
        async with database.connect() as conn:
            assert await conn.scalar(sa.text("SELECT count(*) FROM budget_policy_active")) == 0
