"""Worker recovery fences dispatch and releases only proven unused reservations."""

import asyncio
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from framework.billing.attempt_evidence import transition_attempt_in_session
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.rejected_admission_usage import archive_rejected_admission_usage
from framework.budget.funder_authority import AuthorityConflict
from framework.budget.funder_delivery import deliver_funder_events, enroll_funder_attempt_in_session
from framework.budget.user_redis import UserCounter, UserRedisCounter
from framework.services import outbox_handlers, outbox_service
from tests.integration.test_durable_attempt_evidence import isolated_attempts, scope
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_recovery import recovery_stack
from tests.integration.test_rejected_admission_usage import install_archive, synthetic_payload

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "overrides",
    [
        {"input_tokens": 1},
        {"model_name": "other"},
        {"provider": "other"},
    ],
)
async def test_pre_dispatch_payload_without_no_spend_identity_is_not_retired(monkeypatch, overrides):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await prepared(scope("invalid-recovery"))
        payload = synthetic_payload(attempt, **overrides)
        async with sessions() as session:
            assert not await archive_rejected_admission_usage(session, LlmUsageOutboxPayload.decode(payload), payload)
            await session.commit()
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "pre_dispatch"
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_transitions")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 0


@pytest.mark.parametrize("reserved", [False, True])
async def test_worker_retires_failed_pre_dispatch_and_fences_delayed_reserve(monkeypatch, reserved):
    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        await install_archive(database)
        attempt = await prepared(context)
        attempt_id = uuid.UUID(attempt.attempt_id)
        async with sessions() as session:
            digest = await enroll_funder_attempt_in_session(
                session, tenant_id=attempt.tenant_id, attempt_id=attempt_id, fence=fence
            )
            payload = synthetic_payload(attempt, error_type="DBAPIError")
            await outbox_service.enqueue_outbox_in_session(session, "record_llm_usage", payload)
            await session.execute(sa.text("UPDATE persistence_outbox SET attempts=56"))
            await session.commit()
        if reserved:
            await authority.reserve(fence, attempt_id, digest, Decimal("1"))
            await UserRedisCounter(authority.redis).reserve(
                UserCounter(fence.shard, fence.period_start, "qa"),
                attempt_id,
                digest,
                Decimal("1"),
                Decimal("1000"),
                enforce=False,
            )
        monkeypatch.setitem(outbox_service._handlers, "record_llm_usage", outbox_handlers._record_llm_usage)
        assert await outbox_service.drain_outbox(limit=1) == 1
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert await session.scalar(sa.text("SELECT payload FROM rejected_admission_usage_archive")) == payload
            assert await session.scalar(sa.text("SELECT kind FROM funder_delivery_events")) == "release"
            with pytest.raises(ValueError, match="Invalid attempt transition"):
                await transition_attempt_in_session(
                    session,
                    attempt_id=attempt.attempt_id,
                    tenant_id=attempt.tenant_id,
                    usage_event_key=attempt.usage_event_key,
                    phase="dispatchable",
                    payload={"reason": "late admission"},
                )
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)
        _, user_settled, user_reserved = await UserRedisCounter(authority.redis).read(
            UserCounter(fence.shard, fence.period_start, "qa")
        )
        assert (user_settled, user_reserved) == (0, 0)
        with pytest.raises(AuthorityConflict):
            await authority.reserve(fence, attempt_id, digest, Decimal("1"))
        assert (await authority.read(fence)).reserved_usd == 0


@pytest.mark.parametrize("dispatch_first", [False, True])
async def test_dispatch_and_archive_serialize_on_attempt_lock(monkeypatch, dispatch_first):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await install_archive(database)
        attempt = await prepared(scope("concurrent-recovery"))
        payload = synthetic_payload(attempt, error_type="DBAPIError")
        event = LlmUsageOutboxPayload.decode(payload)

        async def dispatch(session):
            return await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="dispatchable",
                payload={"reason": "admitted"},
            )

        async def archive(session):
            return await archive_rejected_admission_usage(session, event, payload)

        first, second = (dispatch, archive) if dispatch_first else (archive, dispatch)
        async with sessions() as winner, sessions() as loser:
            assert await first(winner) is True
            entered = asyncio.Event()
            execute = loser.execute

            async def observe_lock(*args, **kwargs):
                if "FOR UPDATE" in str(args[0]):
                    entered.set()
                return await execute(*args, **kwargs)

            monkeypatch.setattr(loser, "execute", observe_lock)
            task = asyncio.create_task(second(loser))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                await winner.commit()
                if dispatch_first:
                    assert await asyncio.wait_for(task, timeout=5) is False
                else:
                    with pytest.raises(ValueError, match="Invalid attempt transition"):
                        await asyncio.wait_for(task, timeout=5)
                await loser.commit()
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == (
                "dispatchable" if dispatch_first else "rejected"
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == (
                0 if dispatch_first else 1
            )


async def test_archive_failure_rolls_back_terminal_transition_and_release(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        await install_archive(database)
        attempt = await prepared(context)
        async with sessions() as session:
            await enroll_funder_attempt_in_session(
                session, tenant_id=attempt.tenant_id, attempt_id=uuid.UUID(attempt.attempt_id), fence=fence
            )
            await outbox_service.enqueue_outbox_in_session(session, "record_llm_usage", synthetic_payload(attempt))
            await session.commit()
        monkeypatch.setitem(outbox_service._handlers, "record_llm_usage", outbox_handlers._record_llm_usage)

        def fail_archive(conn, cursor, statement, parameters, context, executemany):
            if "INSERT INTO rejected_admission_usage_archive" in statement:
                raise RuntimeError("injected archive failure")

        sa.event.listen(database.sync_engine, "after_cursor_execute", fail_archive)
        try:
            assert await outbox_service.drain_outbox(limit=1) == 0
        finally:
            sa.event.remove(database.sync_engine, "after_cursor_execute", fail_archive)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "pre_dispatch"
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_transitions")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_delivery_events")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM rejected_admission_usage_archive")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
