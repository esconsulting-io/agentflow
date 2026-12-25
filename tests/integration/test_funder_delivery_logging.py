"""Acknowledgement logs describe committed rows, not merely Redis success."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa

from agentflow_core.budget import funder_delivery as delivery
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from tests.integration.test_funder_recovery import enroll, record, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def acknowledgements(logger):
    return [
        call.kwargs["data"]
        for call in logger.info.call_args_list
        if call.kwargs.get("event") == "funder_delivery_acknowledged"
    ]


async def test_acknowledgement_matches_committed_row_and_is_not_repeated(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        logger = Mock()
        monkeypatch.setattr(delivery, "logger", logger)
        assert await delivery.deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        async with sessions() as session:
            row = (
                (
                    await session.execute(
                        sa.text("SELECT event_id, delivered_generation, claim_token FROM funder_delivery_events")
                    )
                )
                .mappings()
                .one()
            )
        assert row["claim_token"] is None
        assert row["delivered_generation"] == fence.generation
        assert acknowledgements(logger) == [
            {
                "tenant_id": attempt.tenant_id,
                "event_id": str(row["event_id"]),
                "attempt_id": attempt.attempt_id,
                "kind": "settle",
                "generation": str(fence.generation),
            }
        ]
        assert await delivery.deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        assert len(acknowledgements(logger)) == 1


async def test_failed_ack_commit_does_not_log_success_and_replays_safely(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        logger = Mock()
        monkeypatch.setattr(delivery, "logger", logger)
        bounded_session = delivery.bounded_session
        calls = 0

        @asynccontextmanager
        async def fail_ack_commit(factory):
            nonlocal calls
            calls += 1
            async with bounded_session(factory) as session:
                if calls == 2:
                    session.commit = AsyncMock(side_effect=RuntimeError("injected acknowledgement commit failure"))
                yield session

        with monkeypatch.context() as patch:
            patch.setattr(delivery, "bounded_session", fail_ack_commit)
            with pytest.raises(RuntimeError, match="injected acknowledgement commit failure"):
                await delivery.deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id)
        assert acknowledgements(logger) == []
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT delivered_generation FROM funder_delivery_events")) is None
            await session.execute(sa.text("UPDATE funder_delivery_events SET claim_until=now()-interval '1 second'"))
            await session.commit()
        before = await authority.read(fence)
        assert await delivery.deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        assert (await authority.read(fence)).settled_usd == before.settled_usd
        assert len(acknowledgements(logger)) == 1


@pytest.mark.parametrize("guard", ["claim", "generation", "status", "redis"])
async def test_unacknowledged_outcome_never_logs_durable_success(monkeypatch, guard):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        logger = Mock()
        monkeypatch.setattr(delivery, "logger", logger)
        settle = authority.settle

        async def change_guard(*args):
            if guard == "redis":
                raise AuthorityUnavailable("injected Redis failure")
            await settle(*args)
            async with sessions() as session:
                statements = {
                    "claim": "UPDATE funder_delivery_events SET claim_token=NULL",
                    "generation": "UPDATE funder_authorities SET generation=gen_random_uuid()",
                    "status": "UPDATE funder_authorities SET status='rebuilding'",
                }
                await session.execute(sa.text(statements[guard]))
                await session.commit()

        monkeypatch.setattr(authority, "settle", change_guard)
        await delivery.deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id)
        assert acknowledgements(logger) == []
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT delivered_generation FROM funder_delivery_events")) is None
