"""Cap edits survive reply loss and cannot be undone by a delayed recovery owner."""

from decimal import Decimal

import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.funder_policy_changes import (
    deliver_due_policy_changes,
    deliver_funder_policy_change,
    prepare_funder_policy_change_in_session,
    prepare_template_cap_changes_in_session,
)
from agentflow_core.budget.funder_rebuild import rebuild_funder
from tests.integration.test_funder_recovery import enroll, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_cap_change_retries_lost_reply_and_invalidates_old_operator(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, database, context, old, authority):
        await enroll(sessions, authority, old, context)
        async with sessions() as session:
            old_run = await session.scalar(sa.text("SELECT run_id FROM funder_rebuild_runs"))
            change_id = await prepare_funder_policy_change_in_session(
                session,
                previous=old,
                cap_usd=Decimal("2"),
                actor="qa",
                reason="lower cap with one hold",
            )
            await session.commit()
        update = authority.update_policy

        async def lost_reply(*args, **kwargs):
            assert database.pool.checkedout() == 0
            await update(*args, **kwargs)
            raise AuthorityUnavailable("lost cap-update reply")

        monkeypatch.setattr(authority, "update_policy", lost_reply)
        with pytest.raises(AuthorityUnavailable, match="lost cap-update reply"):
            await deliver_funder_policy_change(sessions, authority, change_id=change_id)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "rebuilding"
            assert await session.scalar(sa.text("SELECT cap_usd FROM funder_authorities")) == Decimal("2")
            assert await session.scalar(sa.text("SELECT applied_at FROM funder_policy_changes")) is None
        monkeypatch.setattr(authority, "update_policy", update)
        target = await deliver_funder_policy_change(sessions, authority, change_id=change_id)
        assert await deliver_funder_policy_change(sessions, authority, change_id=change_id) == target
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts, state.available_usd) == (0, 1, 1, 1)
        with pytest.raises(AuthorityUnavailable):
            await rebuild_funder(sessions, authority, old, actor="qa", reason="delayed resume", resume_run_id=old_run)
        assert await authority.read(target) == state


async def test_policy_edit_rollback_does_not_change_authority(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, _, fence, authority):
        async with sessions() as session:
            await prepare_funder_policy_change_in_session(
                session,
                previous=fence,
                cap_usd=Decimal("2"),
                actor="qa",
                reason="rolled back admin edit",
            )
            await session.rollback()
        assert (await authority.read(fence)).available_usd == 1000
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_policy_changes")) == 0
            assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "active"


async def test_worker_finishes_interrupted_cap_change_without_manual_retry(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await enroll(sessions, authority, fence, context)
        async with sessions() as session:
            await prepare_funder_policy_change_in_session(
                session, previous=fence, cap_usd=Decimal("2"), actor="qa", reason="interrupted request"
            )
            await session.commit()
        assert await deliver_due_policy_changes(sessions, authority) == {"applied": 1}
        assert await deliver_due_policy_changes(sessions, authority) == {}
        async with sessions() as session:
            from agentflow_core.budget.funder_delivery import fence_from_row

            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
        state = await authority.read(fence_from_row(row))
        assert (row["cap_usd"], state.reserved_usd, state.available_usd) == (2, 1, 1)


async def test_policy_worker_recovers_missing_redis_after_owner_expires(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await enroll(sessions, authority, fence, context)
        async with sessions() as session:
            await prepare_funder_policy_change_in_session(
                session, previous=fence, cap_usd=Decimal("2"), actor="qa", reason="Redis loss during edit"
            )
            await session.execute(sa.text("UPDATE funder_authorities SET lease_until=now()-interval '1 second'"))
            await session.commit()
        await authority.redis.delete(fence.state_key)
        assert await deliver_due_policy_changes(sessions, authority) == {"checkpointed": 1}
        assert await deliver_due_policy_changes(sessions, authority) == {"applied": 1}
        async with sessions() as session:
            from agentflow_core.budget.funder_delivery import fence_from_row

            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert await session.scalar(sa.text("SELECT applied_at IS NOT NULL FROM funder_policy_changes"))
        state = await authority.read(fence_from_row(row))
        assert (row["cap_usd"], state.reserved_usd, state.available_usd) == (2, 1, 1)


async def test_template_edit_fences_all_template_funders_but_not_scoped_overrides(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, _, _, _), sessions() as session:
        await session.execute(
            sa.text("""
                INSERT INTO funder_authorities(subject_key,period_start,tenant_name,environment,shard_key,
                    generation,policy_digest,cap_usd,status,has_cap_override)
                SELECT s.subject, a.period_start,a.tenant_name,a.environment,a.shard_key,gen_random_uuid(),
                    a.policy_digest,a.cap_usd,'active',s.override
                FROM funder_authorities a CROSS JOIN (VALUES(repeat('b',64),false),(repeat('c',64),true))
                    AS s(subject,override)
            """)
        )
        assert (
            await prepare_template_cap_changes_in_session(
                session, policy_id="default", cap_usd=Decimal("2"), actor="qa", reason="template edit"
            )
            == 2
        )
        await session.commit()
        assert await session.scalar(sa.text("SELECT count(*) FROM funder_policy_changes")) == 2
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM funder_authorities WHERE status='rebuilding' AND cap_usd=2")
            )
            == 2
        )
        assert await session.scalar(sa.text("SELECT cap_usd FROM funder_authorities WHERE has_cap_override")) == 1000
