"""Month rollover advances reviewed identities without changing historical spend."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.funder_delivery import fence_from_row
from agentflow_core.budget.funder_enrollment import enroll_funder
from agentflow_core.budget.funder_rollover import roll_over_due_funders
from agentflow_core.config import settings as config
from tests.integration.test_funder_enrollment import enrollment_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_worker_reports_runtime_identity_mismatch_without_rewriting_authority(monkeypatch):
    async with enrollment_stack(monkeypatch, opening_amounts=("10.25",), tenant_funder=True) as (
        sessions,
        _,
        context,
        fence,
        authority,
    ):
        original = await enroll_funder(
            sessions, authority, fence, actor="qa", reason="retained populated enrollment", context=context
        )
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "development")
        instant = datetime.combine(fence.period_start, datetime.min.time(), tzinfo=timezone.utc)
        with pytest.raises(AuthorityUnavailable, match="different runtime shard"):
            await roll_over_due_funders(sessions, authority, instant=instant)
        async with sessions() as session:
            rows = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().all()
            assert len(rows) == 1
            assert rows[0]["environment"] == fence.shard.environment
            assert rows[0]["generation"] == original.generation
        assert (await authority.read(original)).settled_usd == Decimal("10.25")
        monkeypatch.setattr(config.settings, "ENVIRONMENT", fence.shard.environment)
        assert await roll_over_due_funders(sessions, authority, instant=instant) == {}


@pytest.mark.parametrize("runtime_environment", ["test", "TEST"])
async def test_rollover_advances_enrolled_funders_without_opt_in(monkeypatch, runtime_environment):
    async with enrollment_stack(monkeypatch, opening_amounts=("10.25",), tenant_funder=True) as (
        sessions,
        _,
        context,
        fence,
        authority,
    ):
        original = await enroll_funder(
            sessions,
            authority,
            fence,
            actor="qa",
            reason="reviewed original enrollment",
            context=context,
        )
        next_month = (fence.period_start + timedelta(days=32)).replace(day=1)
        instant = datetime.combine(next_month, datetime.min.time(), tzinfo=timezone.utc)
        monkeypatch.setattr(config.settings, "ENVIRONMENT", runtime_environment)
        target = None
        try:
            assert await roll_over_due_funders(sessions, authority, instant=instant) == {"opened": 1}
            assert await roll_over_due_funders(sessions, authority, instant=instant) == {}
            assert (await authority.read(original)).settled_usd == Decimal("10.25")
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
                rows = (
                    (await session.execute(sa.text("SELECT * FROM funder_authorities ORDER BY period_start")))
                    .mappings()
                    .all()
                )
            assert len(rows) == 2
            target = fence_from_row(rows[1])
            assert target.period_start == next_month
            state = await authority.read(target)
            assert (state.settled_usd, state.reserved_usd, state.available_usd) == (0, 0, 100)
        finally:
            if target is not None:
                keys = [key async for key in authority.redis.scan_iter(match=f"{target.prefix}:*")]
                if keys:
                    await authority.redis.delete(*keys)
