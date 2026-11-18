"""An untouched policy seed must not replace the administrator's saved cap."""

from decimal import Decimal

import pytest
import sqlalchemy as sa

from framework.budget.policy_store import (
    ensure_budget_policy_in_session,
)
from tests.integration.test_funder_cutover import cutover_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_first_provisioning_copies_the_saved_cap_and_keeps_user_policy(monkeypatch):
    from framework.budget.policy import BudgetPolicyDocument

    async with cutover_stack(monkeypatch) as (sessions, _, _, _, _), sessions() as session:
        await session.execute(sa.text("DELETE FROM budget_policy_active"))
        await session.execute(sa.text("DELETE FROM budget_policy_versions"))
        await session.execute(
            sa.text("""
                INSERT INTO tenant_config(id,monthly_budget_usd)
                VALUES ('00000000-0000-0000-0000-000000000001',2000)
            """)
        )
        policy = await ensure_budget_policy_in_session(
            session,
            policy_id="default",
            default_document=BudgetPolicyDocument(
                monthly_cap_usd=Decimal("300"), user_budget_enabled=True, user_monthly_cap_usd=Decimal("100")
            ),
        )
        assert policy.document.monthly_cap_usd == Decimal("2000")
        assert policy.document.user_budget_enabled
        assert policy.document.user_monthly_cap_usd == Decimal("100")
