"""Real PostgreSQL probes for failed admission before provider dispatch."""

from decimal import Decimal

import pytest
import sqlalchemy as sa

from framework.budget.funder_admission import admit_prepared_attempt
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_user_admission_does_not_wait_for_legacy_exclusive_lock(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("100")) as (sessions, _, context, fence, authority):
        attempt = await prepared(context)
        async with sessions() as holder:
            await holder.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended('user_budget:qa', 0))"))
            assert await admit_prepared_attempt(sessions, authority, attempt, fence)
        async with sessions() as session:
            phase = await session.scalar(
                sa.text("SELECT phase FROM provider_attempt_evidence WHERE attempt_id=:id"),
                {"id": attempt.attempt_id},
            )
            assert phase == "dispatchable"
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
        state = await authority.read(fence)
        assert state.reserved_usd == 1
        assert state.settled_usd == 0
