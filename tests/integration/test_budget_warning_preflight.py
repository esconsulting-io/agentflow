"""An open reservation consumes warning headroom before it produces a usage row."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import event

from agentflow_core.app.conversations import budget_warning_service
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from tests.integration.test_budget_hold_release import admitted
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_warning_snapshot_counts_active_reservations(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("10")) as (sessions, database, context, fence, authority):
        monkeypatch.setattr(budget_warning_service, "get_async_session", sessions)
        monkeypatch.setattr(budget_warning_service, "runtime_authority", lambda: authority)
        await admitted(sessions, authority, fence, context)
        checkouts = []

        def checkout(*_args):
            checkouts.append(1)

        read = authority.read

        async def read_without_sql_lease(fence):
            assert database.pool.checkedout() == 0
            return await read(fence)

        monkeypatch.setattr(authority, "read", read_without_sql_lease)
        event.listen(database.sync_engine, "checkout", checkout)
        try:
            snapshot = await budget_warning_service.read_snapshot(
                AttemptFundingEvidence(
                    tenant_id="budget-disposable",
                    user_id="qa",
                    principal_type="human",
                    context=context,
                    captured_at=datetime.now(timezone.utc),
                )
            )
        finally:
            event.remove(database.sync_engine, "checkout", checkout)
        assert len(checkouts) == 1
        assert snapshot.tenant_remaining_percent == 99.9
        assert snapshot.user_remaining_percent == 90
