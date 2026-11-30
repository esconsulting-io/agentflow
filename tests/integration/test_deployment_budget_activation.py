"""Explicit deployment-role provisioning does not initialize a budget."""

import pytest
import sqlalchemy as sa

from tests.integration.test_funder_enrollment import enrollment_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_deployment_recovery_role_provisioning_is_idempotent(monkeypatch):
    from framework.budget.deployment_activation import provision_deployment_recovery_role

    async with enrollment_stack(monkeypatch) as (sessions, _, _, _, _):
        await provision_deployment_recovery_role(sessions)
        await provision_deployment_recovery_role(sessions)
        async with sessions() as session:
            assert await session.scalar(
                sa.text("SELECT pg_has_role(session_user, 'agentflow_budget_recovery', 'MEMBER')")
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
