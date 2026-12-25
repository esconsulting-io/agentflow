"""Current admission failures retain rejection evidence without inventing provider usage."""

from decimal import Decimal

import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_admission import admit_prepared_attempt
from agentflow_core.budget.funder_authority import ReservationDenied
from agentflow_core.budget.funder_enrollment import enroll_funder
from agentflow_core.llm.billing.usage_recording import record_provider_attempt_failure
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_enrollment import enrollment_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_rejected_before_dispatch_produces_no_usage_or_archive_recovery_work(monkeypatch):
    async with enrollment_stack(monkeypatch) as (sessions, _, context, fence, authority):
        current = await enroll_funder(
            sessions, authority, fence, context=context, actor="qa", reason="non-dispatch producer proof"
        )
        attempt = await prepared(context, ceiling=Decimal("101"))
        with pytest.raises(ReservationDenied):
            await admit_prepared_attempt(sessions, authority, attempt, current)
        assert (
            await record_provider_attempt_failure(
                tenant_id=attempt.tenant_id,
                context=None,
                model="openai/gpt-5.4-mini",
                usage_event_key=attempt.usage_event_key,
                duration_ms=0,
                error_type="BudgetLimitReached",
                operation="chat_completion",
                provider_started=False,
                no_spend_proven=True,
            )
            is False
        )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
        state = await authority.read(current)
        assert (state.reserved_usd, state.active_attempts) == (0, 0)
