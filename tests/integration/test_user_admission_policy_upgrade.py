"""An untouched policy seed must not replace the administrator's saved cap."""

from decimal import Decimal

import pytest
import sqlalchemy as sa

from agentflow_core.budget.policy_store import (
    ensure_budget_policy_in_session,
)
from tests.integration.test_durable_attempt_evidence import upgrade_opening_ledger
from tests.integration.test_funder_enrollment import enrollment_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_upgrade_requires_a_durable_policy_before_retiring_saved_cap(monkeypatch):
    from agentflow_core.budget.policy import BudgetPolicyDocument

    async with (
        enrollment_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, _, _),
        sessions() as session,
    ):
        await session.execute(sa.text("DELETE FROM budget_policy_active"))
        await session.execute(sa.text("DELETE FROM budget_policy_versions"))
        await session.execute(
            sa.text("""
                INSERT INTO tenant_config(id,monthly_budget_usd)
                VALUES ('00000000-0000-0000-0000-000000000001',2000)
            """)
        )
        await session.commit()
        with pytest.raises(sa.exc.DBAPIError, match="Initialize the retained tenant cap"):
            async with database.begin() as conn:
                await conn.run_sync(upgrade_opening_ledger)
        saved = await session.scalar(sa.text("SELECT monthly_budget_usd FROM tenant_config"))
        await ensure_budget_policy_in_session(
            session,
            policy_id="default",
            default_document=BudgetPolicyDocument(
                monthly_cap_usd=saved, user_budget_enabled=True, user_monthly_cap_usd=Decimal("100")
            ),
        )
        await session.commit()
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        from agentflow_core.budget.active_policy import get_active_budget_policy_in_session

        policy = await get_active_budget_policy_in_session(session, policy_id="default")
        assert policy.document.monthly_cap_usd == Decimal("2000")
        assert policy.document.user_budget_enabled
        assert policy.document.user_monthly_cap_usd == Decimal("100")
