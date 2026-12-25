"""Reporting survives an unenrolled funder without inventing enforcement state."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints import budget
from agentflow_core.budget.identity import canonical_budget_subject_key
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_store import ensure_budget_policy_in_session
from agentflow_core.database.connection import get_database
from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.api.test_usage_summary import _insert_event

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_tenant_reporting_survives_unenrolled_authority(processing_tenant, monkeypatch):
    db = await get_database()
    async with db.async_session_factory() as session:
        await ensure_budget_policy_in_session(
            session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd=Decimal("100"))
        )
        await session.commit()
    # Distinct funders with real ledger rows, but no tenant-default authority.
    for amount in ("0.28", "0.35"):
        subject = BudgetSubject(provider="test-extension", subject_type="account", subject_id=str(uuid.uuid4()))
        context = BudgetContext(provider="test-extension", funder_subject=subject, attribution_subject=subject)
        await _insert_event(
            tenant=processing_tenant,
            created_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            total_cost_usd=Decimal(amount),
            budget_context=context,
        )
    principal = authenticated_principal_fixture(
        user_id=str(uuid.uuid4()), tenant_name=processing_tenant, token_scopes=["agentflow:admin"]
    )
    app = FastAPI()
    app.include_router(budget.router)
    app.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enforcement = await client.get("/admin/budget")
        assert enforcement.status_code == 503
        assert enforcement.json()["detail"] == (
            "No budget authority is enrolled for the current month. Activate the budget before sending requests."
        )
        response = await client.get("/admin/budget/usage")
    assert response.status_code == 200, response.text
    body = response.json()
    assert next(row["cost_usd_exact"] for row in body["rollups"] if row["rollup_schema"] == "total") == "0.63"
    primary = body["primary_budget"]
    assert primary["enforcement_available"] is False
    assert primary["authority_status"] == "not_enrolled"
    assert primary["enforcement_error"] == enforcement.json()["detail"]
    assert "effective_cap_usd" not in primary
    assert "remaining_usd" not in primary
    assert "authorized_monthly_cost_usd" not in primary
    assert primary["recorded_monthly_cost_usd_exact"] == "0"  # scoped spend is not tenant-funded spend
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM funder_authorities WHERE subject_key=:subject"),
                {"subject": canonical_budget_subject_key(budget.tenant_budget_context(processing_tenant))},
            )
            == 0
        )

        # An existing rebuilding authority is NOT an absent enrollment. It must
        # distinguish first-use initialization from later recovery while keeping
        # reporting readable in both states.
        await session.execute(
            sa.text("""
                INSERT INTO funder_authorities
                    (subject_key, period_start, tenant_name, environment, shard_key,
                     generation, policy_digest, cap_usd, status, epoch, lease_until)
                VALUES (:subject, :period, :tenant, 'local', :digest,
                        :generation, :digest, 100, 'rebuilding', 0, now()+interval '15 seconds')
            """),
            {
                "subject": canonical_budget_subject_key(budget.tenant_budget_context(processing_tenant)),
                "period": datetime.now(timezone.utc).date().replace(day=1),
                "tenant": processing_tenant,
                "digest": "a" * 64,
                "generation": uuid.uuid4(),
            },
        )
        await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        recovering = await client.get("/admin/budget/usage")
        blocked = await client.get("/admin/budget")
    assert recovering.status_code == 200
    assert recovering.json()["primary_budget"]["authority_status"] == "unavailable"
    assert blocked.status_code == 503
    assert blocked.json()["detail"] == (
        "Budget usage is temporarily unavailable because the budget authority is unavailable or synchronizing. "
        "Try again shortly."
    )
    assert blocked.headers["retry-after"] == "30"

    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE funder_authorities SET opening_revision = opening_revision + 1 WHERE subject_key = :subject"
            ),
            {"subject": canonical_budget_subject_key(budget.tenant_budget_context(processing_tenant))},
        )
        await session.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        recovering = await client.get("/admin/budget/usage")
        blocked = await client.get("/admin/budget")
    assert recovering.status_code == 200
    assert recovering.json()["primary_budget"]["authority_status"] == "unavailable"
    assert blocked.status_code == 503
    assert blocked.json()["detail"] == (
        "Budget usage is temporarily unavailable because the budget authority is unavailable or synchronizing. "
        "Try again shortly."
    )
    assert blocked.headers["retry-after"] == "30"

    # Accounting availability must not weaken entitlement checks.
    async def unavailable_entitlement(**_kwargs):
        raise budget.PluginProviderUnavailableError("Directory unavailable")

    monkeypatch.setattr(budget, "resolve_budget_reporting_entitlement", unavailable_entitlement)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        denied_reporting = await client.get("/admin/budget/usage")
    assert denied_reporting.status_code == 503
    assert denied_reporting.json() == {"detail": "Budget reporting authorization is temporarily unavailable."}
