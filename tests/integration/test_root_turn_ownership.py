"""Real PostgreSQL/Redis proof of root-turn ownership: orphans, renewal, inherited work and run settlement."""

from __future__ import annotations

import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from agentflow_core.agents import root_agent_follow_up_service
from agentflow_core.agents.root_agent_follow_up_service import AgentFollowUpResult, trigger_agent_follow_up
from agentflow_core.app.agent_start_service import _schedule_auto_title_if_needed
from agentflow_core.app.conversations import conversation_title_generation
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs.agent_chat_runtime import start_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.conversation_title_store import TITLE_STATE_KEY, TitleState
from agentflow_core.database.job_control.root_turn_authority import RootTurnAuthorityUnavailable, RootTurnLease
from agentflow_core.execution import root_turn
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.root_turn_leases import acquire_root_turn, release_root_turn
from agentflow_core.execution.run_callback_registry import read_run_callback_for_testing, register_run_callback
from agentflow_core.execution_contract import RootTurnAuthorityLost
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.executable import Event, EventMetadata
from agentflow_core.utils import async_tasks, redis_pool
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database]

OWNER = canonical_test_user_id("root-turn-owner")


@pytest.fixture
async def conversation(processing_tenant):
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=OWNER)
    db = await get_database()
    agent_id = RealTestDataFactory.create_unique_id("root-turn-agent")
    await AgentCatalogStore(db).create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
    created = await ConversationService.create_conversation(owner_user_id=OWNER, title="original", agent_id=agent_id)
    yield created
    await ConversationStore(db).delete_conversation(created.id)
    await AgentCatalogStore(db).delete_agent(agent_id)


@pytest.fixture
async def budget_redis(monkeypatch):
    from agentflow_core.config import settings as config_settings

    monkeypatch.setattr(config_settings.settings, "REDIS_URL", os.environ["BUDGET_TEST_REDIS_URL"])
    redis_pool.reset_shared_redis()
    yield
    await redis_pool.close_shared_redis()


async def _start_run(conversation, label: str) -> str:
    return await start_conversation_run(
        conversation_id=conversation.id,
        message_id=RealTestDataFactory.create_unique_id(f"{label}-message"),
        root_call_id=RealTestDataFactory.create_unique_id(f"{label}-root"),
        user_id=OWNER,
        agent_id=conversation.agent_id,
        stream=False,
        origin_type="goal_started",
        execution_kind="background",
    )


async def _expire(conversation_id: str) -> None:
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE conversation_root_turn_leases SET expires_at=clock_timestamp()-interval '1 second' "
                "WHERE conversation_id=:id"
            ),
            {"id": conversation_id},
        )


async def test_takeover_reaps_dead_owner_run_through_service_settlement(
    conversation, processing_tenant, budget_redis, monkeypatch
):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    from agentflow_core.execution import root_turn_leases, run_callback_delivery
    from agentflow_core.security.url_safety import UrlHostResolutionError

    async def unresolved(url):
        raise UrlHostResolutionError(f"Could not resolve {url}")

    # The outbox may try the delivery in the background; the host does not exist, so no DNS server is asked for it.
    monkeypatch.setattr(run_callback_delivery, "assert_url_fetch_allowed", unresolved)

    # Both recorded ownership claims survive the holder. Neither teardown runs.
    monkeypatch.setattr(root_turn, "ROOT_TURN_LEASE_SECONDS", 1)
    monkeypatch.setattr(root_turn_leases, "ROOT_TURN_LEASE_SECONDS", 1)
    run_id = await _start_run(conversation, "dead-owner")
    dead_key = root_turn._LegacyTurnKey(processing_tenant, conversation.id)
    assert await dead_key.claim()
    redis = await redis_pool.get_shared_redis()
    assert 0 < await redis.pttl(dead_key.key) <= 1000
    grant = await acquire_root_turn(conversation.id, "dead-owner", run_id=run_id)
    assert grant is not None
    assert await register_run_callback(run_id, url="https://callbacks.example.test/run", secret="callback-secret")
    assert await read_run_callback_for_testing(run_id) is not None
    async with hold_root_turn(
        tenant_id=processing_tenant, conversation_id=conversation.id, acquisition_timeout_seconds=4
    ) as lease:
        assert lease.authority.generation == grant.authority.generation + 1
        reaped = await ConversationService.get_run(run_id)

    assert reaped is not None and reaped.status == "failed"
    assert reaped.error_info == {
        "error_type": "OrphanedConversationRun",
        "error_message": "Conversation run lost its owner before it settled.",
        "terminal_outcome": "incomplete",
        "recovered": True,
    }
    assert reaped.metadata["orphan_recovered"] is True
    # Settlement went through the service path: the registered completion callback was consumed for delivery.
    assert await read_run_callback_for_testing(run_id) is None


async def test_clean_release_is_not_a_dead_owner(conversation, processing_tenant):
    run_id = await _start_run(conversation, "released-owner")
    grant = await acquire_root_turn(conversation.id, "released-owner", run_id=run_id)
    assert grant is not None
    await release_root_turn(grant.authority)

    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id):
        pass

    run = await ConversationService.get_run(run_id)
    assert run is not None and run.status == "running"


async def test_live_owner_run_is_never_reaped_even_without_heartbeat(conversation):
    run_id = await _start_run(conversation, "live-owner")
    grant = await acquire_root_turn(conversation.id, "live-owner", run_id=run_id)
    assert grant is not None
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE conversation_runs SET updated_at = updated_at - interval '1 day' WHERE id=:id"),
            {"id": run_id},
        )
    stale = await ConversationService.get_run(run_id)
    assert stale is not None
    assert await ConversationService.reap_orphaned_run(stale) is None
    await _expire(conversation.id)
    assert (await ConversationService.reap_orphaned_run(stale)).status == "failed"


async def test_unbound_run_is_reaped_only_after_it_stops_heartbeating(conversation):
    run_id = await _start_run(conversation, "unbound")
    fresh = await ConversationService.get_run(run_id)
    assert fresh is not None
    assert await ConversationService.reap_orphaned_run(fresh) is None
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE conversation_runs SET updated_at = updated_at - interval '1 day' WHERE id=:id"),
            {"id": run_id},
        )
    stale = await ConversationService.get_run(run_id)
    assert stale is not None
    assert (await ConversationService.reap_orphaned_run(stale)).error_info["error_type"] == "OrphanedConversationRun"


async def test_sweep_applies_the_same_orphan_predicate_as_targeted_recovery(conversation):
    owned_run_id = await _start_run(conversation, "sweep-owned")
    owner = await acquire_root_turn(conversation.id, "sweep-owned", run_id=owned_run_id)
    assert owner is not None
    ownerless_run_id = await _start_run(conversation, "sweep-ownerless")
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE conversation_runs SET updated_at = updated_at - interval '1 day' WHERE id = ANY(:ids)"),
            {"ids": [owned_run_id, ownerless_run_id]},
        )

    assert conversation.id in await ConversationService.sweep_orphaned_runs()

    owned = await ConversationService.get_run(owned_run_id)
    ownerless = await ConversationService.get_run(ownerless_run_id)
    assert owned is not None and owned.status == "running"
    assert ownerless is not None and ownerless.status == "failed"
    assert ownerless.error_info["error_type"] == "OrphanedConversationRun"
    assert ownerless.metadata["orphan_recovered"] is True
    await release_root_turn(owner.authority)


def _fast_renewal(monkeypatch) -> None:
    monkeypatch.setattr(root_turn, "ROOT_TURN_RENEWAL_SECONDS", 0.05)
    monkeypatch.setattr(root_turn, "ROOT_TURN_RENEW_RETRY_INITIAL_SECONDS", 0.02)
    monkeypatch.setattr(root_turn, "ROOT_TURN_RENEW_RETRY_MAX_SECONDS", 0.05)
    monkeypatch.setattr(root_turn, "ROOT_TURN_LEASE_SECONDS", 60.0)


async def _lease_expiry(conversation_id: str):
    async with get_async_session() as session:
        return await session.scalar(
            sa.text("SELECT expires_at FROM conversation_root_turn_leases WHERE conversation_id=:id"),
            {"id": conversation_id},
        )


async def test_renewal_retries_transient_failures_and_keeps_authority(conversation, processing_tenant, monkeypatch):
    _fast_renewal(monkeypatch)
    real_renew = root_turn.renew_root_turn
    attempts: list[str] = []

    async def flaky_renew(authority):
        attempts.append("attempt")
        if len(attempts) <= 2:
            # Fault injection at the database boundary: the first two renewals cannot reach PostgreSQL.
            raise RootTurnAuthorityUnavailable("Root-turn database authority is unavailable")
        await real_renew(authority)

    monkeypatch.setattr(root_turn, "renew_root_turn", flaky_renew)
    run = await ConversationService.create_run(
        conversation_id=conversation.id, root_call_id="renewal-proof", user_id=OWNER, message_id=None
    )
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, run_id=run.id) as lease:
        acquired_expiry = await _lease_expiry(conversation.id)
        async with asyncio.timeout(5):
            while len(attempts) < 3:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert lease.lost is None
        assert await _lease_expiry(conversation.id) > acquired_expiry
        with bind_root_turn(lease):
            await ConversationService.update_conversation(conversation.id, title="still owned")
            await ConversationService.finalize_run(run.id, status="completed")
    assert (await ConversationService.get_conversation(conversation.id)).title == "still owned"


async def test_renewal_revokes_only_after_validity_is_exhausted(conversation, processing_tenant, monkeypatch):
    _fast_renewal(monkeypatch)
    monkeypatch.setattr(root_turn, "ROOT_TURN_RENEW_EXPIRY_MARGIN_SECONDS", 0.1)
    attempts: list[float] = []

    async def unavailable_renew(_authority):
        attempts.append(asyncio.get_running_loop().time())
        raise RootTurnAuthorityUnavailable("Root-turn database authority is unavailable")

    monkeypatch.setattr(root_turn, "renew_root_turn", unavailable_renew)
    with pytest.raises(RootTurnAuthorityLost):
        async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id) as lease:
            lease.valid_until = time.monotonic() + 0.6  # from here, so a slow acquisition cannot use it up
            with bind_root_turn(lease):
                await asyncio.sleep(5)
    assert len(attempts) > 1
    assert isinstance(lease.lost, RootTurnAuthorityUnavailable)


async def test_replaced_owner_is_revoked_on_first_renewal(conversation, processing_tenant, monkeypatch):
    _fast_renewal(monkeypatch)
    with pytest.raises(RootTurnAuthorityLost):
        async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id) as lease:
            with bind_root_turn(lease):
                await _expire(conversation.id)
                successor = await acquire_root_turn(conversation.id, "successor")
                assert successor is not None
                await asyncio.sleep(5)
    assert isinstance(lease.lost, RootTurnAuthorityLost)


async def test_released_or_lost_producer_cannot_insert_late_generated_parts(conversation, processing_tenant):
    from agentflow_core.execution.recording import ExecutionService

    go = asyncio.Event()

    async def late_text(call_id: str, part_id: str) -> None:
        await asyncio.wait_for(go.wait(), timeout=5)
        await ExecutionService.record_agent_text_segment(
            conversation_id=conversation.id,
            call_id=call_id,
            root_call_id=call_id,
            content="This producer no longer owns the response",
            seq=100,
            part_id=part_id,
            parent_call_id=None,
        )

    first = await ConversationService.create_run(
        conversation_id=conversation.id,
        root_call_id="late_clean_root",
        user_id=OWNER,
    )
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, run_id=first.id) as lease:
        with bind_root_turn(lease):
            released_write = asyncio.create_task(late_text("late_clean_root", "late_after_release"))
            await ConversationService.finalize_run(first.id, status="completed")
    go.set()
    with pytest.raises(RootTurnAuthorityLost):
        await asyncio.wait_for(released_write, timeout=5)

    go.clear()
    second = await ConversationService.create_run(
        conversation_id=conversation.id,
        root_call_id="late_lost_root",
        user_id=OWNER,
    )
    with pytest.raises(RootTurnAuthorityLost):
        async with hold_root_turn(
            tenant_id=processing_tenant, conversation_id=conversation.id, run_id=second.id
        ) as lease:
            with bind_root_turn(lease):
                lost_write = asyncio.create_task(late_text("late_lost_root", "late_after_loss"))
                lease.revoke(RootTurnAuthorityLost("Root-turn lease was expired or replaced"))
    go.set()
    with pytest.raises(RootTurnAuthorityLost):
        await asyncio.wait_for(lost_write, timeout=5)
    db = await get_database()
    assert await ConversationPartReadStore(db).get_conversation_part("late_after_release") is None
    assert await ConversationPartReadStore(db).get_conversation_part("late_after_loss") is None


def _record_settlement_logs(monkeypatch) -> list[tuple[str, str, str]]:
    from agentflow_core.chat_runs import agent_chat_runtime

    records: list[tuple[str, str, str]] = []
    for level in ("info", "error"):
        emit = getattr(agent_chat_runtime.logger, level)

        def record(message, *args, _level=level, _emit=emit, **kwargs):
            if str(kwargs.get("event", "")).startswith("conversation_run."):
                records.append((_level, kwargs["event"], message))
            return _emit(message, *args, **kwargs)

        monkeypatch.setattr(agent_chat_runtime.logger, level, record)
    return records


@pytest.mark.parametrize("status", ["failed", "completed"])
async def test_a_turn_whose_conversation_was_deleted_settles_without_an_error(
    conversation, processing_tenant, monkeypatch, status
):
    """Deleting a chat mid-turn ends the turn's authority; settling it is expected, not an incident."""
    from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run

    records = _record_settlement_logs(monkeypatch)
    run_id = await _start_run(conversation, "deleted-mid-turn")
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, run_id=run_id) as lease:
        with bind_root_turn(lease):
            assert await ConversationService.delete_conversation(conversation.id)
            failure = await settle_conversation_run(run_id=run_id, status=status)

    assert failure is not None
    assert failure["error_type"] == "RootTurnAuthorityLost"
    assert failure["requested_status"] == status
    assert await ConversationService.get_run(run_id) is None
    assert [(level, event) for level, event, _ in records] == [("info", "conversation_run.settle_skipped_run_deleted")]


async def test_a_replaced_owner_failing_its_turn_still_reports_the_lost_authority(
    conversation, processing_tenant, monkeypatch
):
    """Losing the lease on a live conversation stays an error, and the run is still settled failed."""
    from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run

    records = _record_settlement_logs(monkeypatch)
    run_id = await _start_run(conversation, "replaced-mid-turn")
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, run_id=run_id) as lease:
        with bind_root_turn(lease):
            await _expire(conversation.id)
            successor = await acquire_root_turn(conversation.id, "successor")
            assert successor is not None
            failure = await settle_conversation_run(run_id=run_id, status="failed")

    assert failure is not None and failure["error_type"] == "RootTurnAuthorityLost"
    settled = await ConversationService.get_run(run_id)
    assert settled is not None and settled.status == "failed"
    assert [(level, event, message) for level, event, message in records] == [
        (
            "error",
            "conversation_run.finalize_failed",
            f"Failed to settle conversation run {run_id} as failed; retrying without its root-turn lease",
        )
    ]
    await release_root_turn(successor.authority)


@pytest.mark.parametrize("operation", ["tool_async", "sub_agent_async"])
async def test_async_job_admission_requires_its_live_root_in_the_insertion_transaction(conversation, operation):
    """A stale root cannot queue paid child work, while independent and exact live-root dispatch still work."""
    from agentflow_core.batch.job_store import create_job, get_status, mark_processing
    from agentflow_core.database.base import ConversationPartData
    from agentflow_core.database.job_control.job_claim import job_claim_scope
    from agentflow_core.execution_contract import build_execution_part_id
    from agentflow_core.job_admission import JobMetadata

    run_id = await _start_run(conversation, "async-dispatch")
    grant = await acquire_root_turn(conversation.id, "async-dispatch", run_id=run_id)
    assert grant is not None
    lease = RootTurnLease(
        grant.authority,
        time.monotonic() + 60,
        run_id=grant.run_id,
        root_call_id=grant.root_call_id,
    )
    prefix = RealTestDataFactory.create_unique_id("dispatch-fence")
    job_ids = [
        f"{prefix}-{kind}"
        for kind in ("independent", "live", "foreign", "expired", "released", "nested", "stale-claim")
    ]

    async def enqueue(job_id, *, conversation_id=conversation.id, parent_call_id=grant.root_call_id):
        return await create_job(
            job_id,
            OWNER,
            [{"tool_call_id": job_id, "input": {}}],
            JobMetadata(
                operation=operation,
                config={
                    "conversation_id": conversation_id,
                    "tool_call_id": job_id,
                    "root_call_id": grant.root_call_id,
                    "parent_call_id": parent_call_id,
                },
                model_policy_overlay=None,
                runtime_scope_snapshot=None,
            ),
        )

    try:
        assert await enqueue(job_ids[0]) is None
        with bind_root_turn(lease):
            await ConversationPartStore(await get_database()).create_conversation_part(
                ConversationPartData(
                    id=build_execution_part_id(conversation.id, job_ids[1]),
                    conversation_id=conversation.id,
                    part_type="tool_request" if operation == "tool_async" else "sub_agent_request",
                    call_id=job_ids[1],
                    parent_call_id=grant.root_call_id,
                    root_call_id=grant.root_call_id,
                    seq=0,
                    input_data={},
                    status="running",
                )
            )
            assert await enqueue(job_ids[1]) is None
            with pytest.raises(RootTurnAuthorityLost):
                await enqueue(job_ids[2], conversation_id="another-conversation")
        await _expire(conversation.id)
        successor = await acquire_root_turn(conversation.id, "replacement-dispatch")
        assert successor is not None and successor.authority.generation > grant.authority.generation
        with bind_root_turn(lease), pytest.raises(RootTurnAuthorityLost):
            await enqueue(job_ids[3])

        # Keep the raw inherited ContextVar after release: current_root_turn() hides this lease,
        # but the producer must not thereby become an independent dispatcher.
        released = RootTurnLease(grant.authority, time.monotonic() + 60)
        with bind_root_turn(released):
            released.released = True
            with pytest.raises(RootTurnAuthorityLost):
                await enqueue(job_ids[4])

        # The already-admitted child's real claim owns its nested dispatch even after root takeover.
        # Its new request is not inserted yet; exact parent lineage authorizes that scope, not a sibling.
        claim = await mark_processing(job_ids[1])
        assert claim is not None
        with job_claim_scope(claim):
            assert await enqueue(job_ids[5], parent_call_id=job_ids[1]) is None
        async with get_async_session() as session, session.begin():
            await session.execute(
                sa.text("UPDATE batch_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:id"),
                {"id": job_ids[1]},
            )
        with job_claim_scope(claim), pytest.raises(RootTurnAuthorityLost):
            await enqueue(job_ids[6], parent_call_id=job_ids[1])
        assert [(await get_status(job_id))["status"] for job_id in job_ids[:2]] == ["queued", "processing"]
        assert (await get_status(job_ids[5]))["status"] == "queued"
        assert [await get_status(job_id) for job_id in [*job_ids[2:5], job_ids[6]]] == [None, None, None, None]
        async with get_async_session() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM batch_job_items WHERE job_id=ANY(:ids)"),
                    {"ids": job_ids},
                )
                == 3
            )
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=ANY(:ids)"), {"ids": job_ids})


@pytest.mark.parametrize("turn_end", ["clean_release", "release_in_flight", "authority_lost"])
async def test_auto_title_scheduled_in_turn_persists_however_the_turn_ends(
    conversation, processing_tenant, monkeypatch, turn_end
):
    prepared_run = SimpleNamespace(
        should_auto_title=True,
        capability_query="Quarterly pipeline review for Acme",
        initial_seq=1,
        user_seq=0,
        request_context=SimpleNamespace(budget_context=None, automated=False),
    )
    # An ordinary rename is manual; an untitled conversation is the automatic-title case.
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "UPDATE conversations SET title='New Conversation', extra_metadata=extra_metadata || "
                "jsonb_build_object(CAST(:key AS text), CAST(:state AS jsonb)) WHERE id=:id"
            ),
            {"id": conversation.id, "key": TITLE_STATE_KEY, "state": json.dumps(TitleState().model_dump())},
        )
        await session.commit()
    pending = await ConversationService.get_conversation(conversation.id)
    title_service = conversation_title_generation.title_service
    generated_title = "Owned title after turn settlement"
    provider = AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=generated_title))])
    )
    # Replace only the title provider response. Real helper resolution, title
    # refresh ownership and persistence must survive the independent task lifetime.
    monkeypatch.setattr(title_service, "llm_service", SimpleNamespace(create_chat_completion=provider))
    # Gate the shared service's generation so the title writes only once the turn is ending.
    title_gate = asyncio.Event()
    generate = title_service._do_generate_title

    async def gated_generate(*args, **kwargs):
        await title_gate.wait()
        return await generate(*args, **kwargs)

    monkeypatch.setattr(title_service, "_do_generate_title", gated_generate)
    already_running = set(async_tasks._background_tasks.get())

    async def run_title() -> None:
        title_gate.set()
        (title_task,) = set(async_tasks._background_tasks.get()) - already_running
        await asyncio.wait_for(title_task, timeout=30)

    async def held_turn() -> RootTurnLease:
        async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id) as lease:
            with bind_root_turn(lease):
                _schedule_auto_title_if_needed(prepared_run, conversation=pending, user_settings={})
                if turn_end == "authority_lost":
                    lease.revoke(RootTurnAuthorityLost("Root-turn lease was expired or replaced"))
        return lease

    async def turn_releasing_while_title_writes() -> RootTurnLease:
        grant = await acquire_root_turn(conversation.id, RealTestDataFactory.create_unique_id("title-attempt"))
        assert grant is not None
        lease = RootTurnLease(grant.authority, time.monotonic() + 60)
        with bind_root_turn(lease):
            _schedule_auto_title_if_needed(prepared_run, conversation=pending, user_settings={})
            # The database no longer names this owner, but the owner has not yet marked its lease released.
            await release_root_turn(grant.authority)
            await run_title()
        return lease

    turn = turn_releasing_while_title_writes() if turn_end == "release_in_flight" else held_turn()
    (outcome,) = await asyncio.gather(asyncio.create_task(turn), return_exceptions=True)
    if turn_end == "authority_lost":
        assert isinstance(outcome, RootTurnAuthorityLost)
    else:
        assert isinstance(outcome, RootTurnLease)
        assert outcome.lost is None
    if turn_end != "release_in_flight":
        await run_title()
    persisted = await ConversationService.get_conversation(conversation.id)
    assert persisted.title == generated_title
    provider.assert_awaited_once()
    assert "Quarterly pipeline review for Acme" in provider.await_args.kwargs["messages"][-1]["content"]


async def _run_status(run_id: str) -> str:
    run = await ConversationService.get_run(run_id)
    assert run is not None
    return run.status


async def _follow_up(conversation, run_id: str, turn) -> AgentFollowUpResult:
    seed = RealTestDataFactory.create_unique_id("seed")

    async def fake_turn(**_kwargs) -> AgentFollowUpResult:
        return await turn(seed)

    accepted = await ConversationService.get_run(run_id)
    assert accepted is not None and accepted.root_call_id is not None
    original = root_agent_follow_up_service._run_follow_up_turn
    root_agent_follow_up_service._run_follow_up_turn = fake_turn
    try:
        return await trigger_agent_follow_up(
            conversation_id=conversation.id,
            prompt="Continue the goal.",
            seed_part_id=seed,
            trigger_type="goal_started",
            trigger_display="Goal started",
            call_id_prefix="goal_start",
            conversation_run_id=run_id,
            root_call_id=accepted.root_call_id,
            run_user_id=OWNER,
        )
    finally:
        root_agent_follow_up_service._run_follow_up_turn = original


@pytest.mark.parametrize(
    ("outcome", "expected_status", "expected_error"),
    [
        ("execution_timeout", "failed", "ExecutionTimeout"),
        ("user_stopped", "cancelled", "OperationCancelled"),
        ("error", "failed", "ChatError"),
    ],
)
async def test_hidden_turn_settles_unsuccessful_events_without_acknowledging_receipt(
    conversation, monkeypatch, outcome, expected_status, expected_error
):
    from agentflow_core.agents.agent_factory import AgentFactory

    run_id = await _start_run(conversation, "hidden-terminal")
    run = await ConversationService.get_run(run_id)

    async def events(*, call_id, **_kwargs):
        if outcome == "error":
            yield Event.error(call_id=call_id, error_message="fixture failure", error_type="ChatError")
        else:
            yield Event.end(call_id, metadata=EventMetadata().with_terminal_outcome(outcome))

    monkeypatch.setattr(
        AgentFactory,
        "create_from_db",
        AsyncMock(
            return_value=SimpleNamespace(run=events, config=AgentConfig(id=conversation.agent_id, name="Fixture"))
        ),
    )
    after_turn = AsyncMock()
    result = await trigger_agent_follow_up(
        conversation_id=conversation.id,
        prompt="Continue the requested work.",
        seed_part_id=RealTestDataFactory.create_unique_id("terminal-seed"),
        trigger_type="goal_started",
        trigger_display="Goal started",
        call_id_prefix="goal_start",
        conversation_run_id=run_id,
        root_call_id=run.root_call_id,
        run_user_id=OWNER,
        after_turn=after_turn,
        receipt=True,
    )
    assert result.error["error_type"] == expected_error
    after_turn.assert_not_awaited()
    assert await _run_status(run_id) == expected_status
    seed = await ConversationService.get_conversation_part(result.seed_part_id, conversation_id=conversation.id)
    persisted = await ConversationService.get_conversation(conversation.id)
    assert seed is not None and seed.seq in persisted.metadata["unconsumed_receipt_seqs"]


@pytest.fixture
def status_at_release(monkeypatch):
    observed: list[str] = []
    real_release = root_turn.release_root_turn

    def observe(run_id: str):
        async def release(authority):
            observed.append(await _run_status(run_id))
            await real_release(authority)

        monkeypatch.setattr(root_turn, "release_root_turn", release)
        return observed

    return observe


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [("success", "completed"), ("reported_error", "failed"), ("skipped", "completed")],
)
async def test_follow_up_settles_its_run_before_releasing_the_turn(conversation, status_at_release, outcome, expected):
    run_id = await _start_run(conversation, f"follow-up-{outcome}")
    observed = status_at_release(run_id)

    async def turn(seed: str) -> AgentFollowUpResult:
        from agentflow_core.database.job_control.root_turn_authority import current_root_turn
        from agentflow_core.execution.recording import ExecutionService

        assert await _run_status(run_id) == "running"
        lease = current_root_turn()
        assert lease is not None and lease.run_id == run_id
        if outcome != "skipped":
            await ExecutionService.record_agent_text_segment(
                conversation_id=conversation.id,
                call_id=lease.root_call_id,
                parent_call_id=None,
                root_call_id=lease.root_call_id,
                content="Owned follow-up effect",
                seq=1,
                part_id=f"followup_{seed}",
            )
        if outcome == "skipped":
            return AgentFollowUpResult(seed_part_id=seed, skipped=True)
        error = {"error_type": "ProviderError", "error_message": "failed"} if outcome == "reported_error" else None
        return AgentFollowUpResult(seed_part_id=seed, skipped=False, error=error, root_call_id=lease.root_call_id)

    await _follow_up(conversation, run_id, turn)
    assert observed == [expected]
    # A later owner acquiring the released turn leaves the settled outcome alone.
    assert (await acquire_root_turn(conversation.id, "next-owner")) is not None
    assert await _run_status(run_id) == expected


async def test_follow_up_raising_after_lease_loss_keeps_its_exception_and_fails_its_run(conversation):
    run_id = await _start_run(conversation, "follow-up-lost")

    async def turn(_seed: str) -> AgentFollowUpResult:
        await _expire(conversation.id)
        raise RuntimeError("model provider crashed")

    with pytest.raises(RuntimeError, match="model provider crashed"):
        await _follow_up(conversation, run_id, turn)
    run = await ConversationService.get_run(run_id)
    assert run is not None and run.status == "failed"
    assert run.error_info["requested_status"] == "failed"
    assert run.error_info["terminal_outcome"] == "incomplete"


async def test_follow_up_that_cannot_acquire_still_settles_its_run(conversation, monkeypatch):
    run_id = await _start_run(conversation, "follow-up-busy")
    holder = await acquire_root_turn(conversation.id, "busy-holder")
    assert holder is not None
    monkeypatch.setattr(root_turn, "ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS", 0.3)

    async def turn(_seed: str) -> AgentFollowUpResult:
        raise AssertionError("the turn must not run without ownership")

    with pytest.raises(root_turn.RootTurnBusy):
        await _follow_up(conversation, run_id, turn)
    run = await ConversationService.get_run(run_id)
    assert run is not None and run.status == "failed"
    assert run.error_info["error_type"] == "RootTurnBusy"


async def test_rolling_deploy_turns_exclude_redis_only_holders(conversation, processing_tenant, budget_redis):
    redis = await redis_pool.get_shared_redis()
    key = f"agentflow_conversation_follow_up_lock:{redis_pool.redis_key_segment(processing_tenant)}:{conversation.id}"
    # A pod on the Redis-only protocol is running this conversation's turn.
    await redis.set(key, "redis-only-pod", px=60_000)
    waited = asyncio.Event()

    async def announce_wait() -> None:
        waited.set()

    async def turn() -> None:
        async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, on_wait=announce_wait):
            held = await redis.get(key)
            assert held is not None and held != "redis-only-pod"

    owner = asyncio.create_task(turn())
    await asyncio.wait_for(waited.wait(), timeout=5)
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text("SELECT owner_id FROM conversation_root_turn_leases WHERE conversation_id=:id"),
                {"id": conversation.id},
            )
            is None
        )
    await redis.delete(key)
    await asyncio.wait_for(owner, timeout=5)
    assert await redis.get(key) is None


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def publish(self, event) -> None:
        self.events.append(event)

    async def finish(self) -> None:
        return None


async def test_turn_whose_finalization_fails_settles_failed_without_success_memory(
    conversation, processing_tenant, monkeypatch
):
    from agentflow_core.chat_runs import agent_chat_runtime
    from agentflow_core.chat_runs.agent_chat_runtime import consume_agent_chat_stream

    run_id = await _start_run(conversation, "finalization-fails")
    root_call_id = (await ConversationService.get_run(run_id)).root_call_id
    sink = _RecordingSink()
    memory_scheduled: list[str] = []

    async def completed_turn():
        yield {"type": "end", "call_id": root_call_id, "root_call_id": root_call_id, "content": {"result": "done"}}
        # The owner dies after END reached the client but before the run is finalized.
        await _expire(conversation.id)

    monkeypatch.setattr(
        agent_chat_runtime,
        "schedule_memory_creation",
        lambda conversation_id, *_args, **_kwargs: memory_scheduled.append(conversation_id),
    )
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, run_id=run_id) as lease:
        with bind_root_turn(lease):
            result = await consume_agent_chat_stream(
                event_generator=completed_turn(),
                sink=sink,
                conversation_id=conversation.id,
                user_id=OWNER,
                tenant_name=processing_tenant,
                agent_id=conversation.agent_id,
                root_call_id=root_call_id,
                lock_lease=None,
                conversation_run_id=run_id,
                error_event_factory=lambda call_id, info: {"type": "error", "call_id": call_id, "content": info},
            )

    assert result.status == "failed"
    run = await ConversationService.get_run(run_id)
    assert run is not None and run.status == "failed"
    assert run.error_info["requested_status"] == "completed"
    assert result.error_info == run.error_info
    assert [event["type"] for event in sink.events] == ["end", "error"]
    assert memory_scheduled == []


async def test_renewed_turn_keeps_the_legacy_key_past_its_ttl(
    conversation, processing_tenant, budget_redis, monkeypatch
):
    # The lease clock starts before acquisition, so the lease keeps its full length: a slow acquisition must not
    # expire it. Only the key's remaining TTL is cut short, once, immediately before the first renewal.
    _fast_renewal(monkeypatch)
    redis = await redis_pool.get_shared_redis()
    key = f"agentflow_conversation_follow_up_lock:{redis_pool.redis_key_segment(processing_tenant)}:{conversation.id}"
    renewed = asyncio.Event()
    expiries: list[int] = []
    real_renew = root_turn._LegacyTurnKey.renew

    async def observe_renewal(bridge):
        if not expiries:
            assert await redis.pexpire(key, 1000)
            expiries.append(await redis.pexpiretime(key))
        await real_renew(bridge)
        renewed.set()

    monkeypatch.setattr(root_turn._LegacyTurnKey, "renew", observe_renewal)
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id):
        token = await redis.get(key)
        assert token is not None
        # Sample on successful heartbeats. Redis measures both the original expiry and
        # the observation time, so a delayed test task cannot mistake an early renewal for survival.
        async with asyncio.timeout(30):  # only bounds a renewal that stopped
            while True:
                await renewed.wait()
                renewed.clear()
                async with redis.pipeline() as snapshot:
                    (seconds, micros), current, ttl = await snapshot.time().get(key).pttl(key).execute()
                (original_expiry,) = expiries
                assert original_expiry > 0
                if seconds * 1000 + micros // 1000 > original_expiry:
                    break
        assert current == token
        assert 0 < ttl <= 60_000
    assert await redis.get(key) is None


async def test_turn_exit_stops_renewal_whose_call_swallows_the_cancel(
    conversation, processing_tenant, budget_redis, monkeypatch
):
    """Python 3.11's ``asyncio.wait_for`` (inside redis-py) can drop a cancel; the turn must still exit."""
    _fast_renewal(monkeypatch)
    real_renew = root_turn._LegacyTurnKey.renew
    renewal_started = asyncio.Event()
    swallowed: list[bool] = []

    async def renew_that_swallows_cancel(bridge):
        renewal_started.set()
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            if swallowed:
                raise
            # Once, the call completes instead of raising, as a swallowed cancel does.
            task = asyncio.current_task()
            assert task is not None
            task.uncancel()
            swallowed.append(True)
        await real_renew(bridge)

    monkeypatch.setattr(root_turn._LegacyTurnKey, "renew", renew_that_swallows_cancel)
    redis = await redis_pool.get_shared_redis()
    key = f"agentflow_conversation_follow_up_lock:{redis_pool.redis_key_segment(processing_tenant)}:{conversation.id}"
    async with asyncio.timeout(10):
        async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id):
            await renewal_started.wait()
    assert swallowed == [True]
    assert await redis.get(key) is None


async def test_renewal_after_redis_expiry_cannot_recreate_the_key(
    conversation, processing_tenant, budget_redis, monkeypatch
):
    _fast_renewal(monkeypatch)
    redis = await redis_pool.get_shared_redis()
    real_renew = root_turn._LegacyTurnKey.renew
    key = f"agentflow_conversation_follow_up_lock:{redis_pool.redis_key_segment(processing_tenant)}:{conversation.id}"
    rejected_renewals = []

    async def expire_before_renewal(bridge):
        expired = await redis.pexpireat(key, 1)
        try:
            await real_renew(bridge)
        except RootTurnAuthorityLost:
            # Inspect before the context manager's release could hide a recreated key.
            rejected_renewals.append((expired, await redis.get(key)))
            raise

    monkeypatch.setattr(root_turn._LegacyTurnKey, "renew", expire_before_renewal)
    with pytest.raises(RootTurnAuthorityLost):
        async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id) as lease:
            with bind_root_turn(lease):
                await asyncio.wait_for(asyncio.Event().wait(), timeout=30)
    assert rejected_renewals == [(True, None)]
    assert await redis.get(key) is None


async def test_lost_bridge_token_stops_the_turn_without_deleting_the_successor(
    conversation, processing_tenant, budget_redis, monkeypatch
):
    _fast_renewal(monkeypatch)
    redis = await redis_pool.get_shared_redis()
    key = f"agentflow_conversation_follow_up_lock:{redis_pool.redis_key_segment(processing_tenant)}:{conversation.id}"
    with pytest.raises(RootTurnAuthorityLost):
        async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id) as lease:
            with bind_root_turn(lease):
                await redis.set(key, "redis-only-owner", px=5000)
                await asyncio.wait_for(asyncio.Event().wait(), timeout=2)
    assert await redis.get(key) == "redis-only-owner"
    await redis.delete(key)


@pytest.mark.parametrize("terminal_outcome", [None, "user_stopped", "blocked"])
async def test_stream_failure_keeps_bounded_redacted_diagnostics_through_run_settlement(
    conversation, processing_tenant, terminal_outcome
):
    """A terminal provider error survives trailing END in root and delegated persistence paths."""
    from agentflow_core.chat_runs.agent_chat_runtime import consume_agent_chat_stream
    from agentflow_core.models.executable import Event, EventMetadata
    from agentflow_core.workers.background_execution import _consume_background_runner_events

    run_id = await _start_run(conversation, "empty-provider-response")
    root_call_id = (await ConversationService.get_run(run_id)).root_call_id
    attempts = [
        {
            "turn": turn,
            "content_characters": 0,
            "provider_text": "unreviewed provider output",
            "prepare_model_stream": {"usage_event_key": "api_key=secret-diagnostic-value"},
            "stream_model_response": {
                "responses_terminal_status": "completed",
                "responses_visible_output_empty": True,
                "responses_terminal_public_text_characters": 0,
                "finish_reason": "x" * 2000,
                "raw_reasoning": "private reasoning",
            },
        }
        for turn in range(6)
    ]

    async def failed_stream():
        yield Event.error(
            call_id=root_call_id,
            root_call_id=root_call_id,
            error_type="LLMEmptyResponseError",
            error_message="Provider returned no usable content",
            metadata=EventMetadata(additional_data={"llm_stream_diagnostics": attempts, "secret": "private metadata"}),
        )
        yield Event.end(
            call_id=root_call_id,
            root_call_id=root_call_id,
            result=None,
            metadata=EventMetadata(additional_data={"terminal_outcome": terminal_outcome})
            if terminal_outcome
            else None,
        )

    background_result, background_status, _run_metadata = await _consume_background_runner_events(
        runner=failed_stream(),
        conversation_id=conversation.id,
        root_call_id=root_call_id,
        job_id="diagnostic-boundary",
        role="sub-agent",
        tool_call_id=root_call_id,
    )
    assert background_status == ("cancelled" if terminal_outcome else "failed")
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, run_id=run_id) as lease:
        with bind_root_turn(lease):
            result = await consume_agent_chat_stream(
                event_generator=failed_stream(),
                sink=_RecordingSink(),
                conversation_id=conversation.id,
                user_id=OWNER,
                tenant_name=processing_tenant,
                agent_id=conversation.agent_id,
                root_call_id=root_call_id,
                lock_lease=None,
                conversation_run_id=run_id,
                schedule_memory=False,
            )
    saved = await ConversationService.get_run(run_id)
    if terminal_outcome:
        assert result.status == saved.status == "cancelled"
        assert saved.error_info is None
        assert background_result["terminal_outcome"] == terminal_outcome
        return
    assert result.status == saved.status == "failed"
    assert saved.error_info["error_type"] == "LLMEmptyResponseError"
    diagnostics = saved.error_info["llm_stream_diagnostics"]
    assert diagnostics == background_result["llm_stream_diagnostics"]
    assert [attempt["turn"] for attempt in diagnostics] == [2, 3, 4, 5]
    for attempt in diagnostics:
        assert attempt["stream_model_response"]["responses_visible_output_empty"] is True
        assert len(attempt["stream_model_response"]["finish_reason"]) <= 512
    encoded = json.dumps(saved.error_info)
    for private in ("secret-diagnostic-value", "unreviewed provider output", "private reasoning", "private metadata"):
        assert private not in encoded


@pytest.mark.parametrize("background", [False, True], ids=["foreground", "background"])
async def test_follow_up_without_precreated_run_uses_real_nullable_message_owner(conversation, monkeypatch, background):
    from agentflow_core.database.job_control.root_turn_authority import current_root_turn
    from agentflow_core.database.migration_models import EXECUTION_KIND_KEY
    from agentflow_core.execution.recording import ExecutionService

    observed = []
    seed_part_id = RealTestDataFactory.create_unique_id("nullable-seed")

    async def scripted_turn():
        # Runs under the lease in place of the agent; returning no prompt skips the seed and the model call.
        lease = current_root_turn()
        assert lease is not None and lease.run_id is not None
        run = await ConversationService.get_run(lease.run_id)
        assert run is not None and run.message_id == (seed_part_id if background else None)
        assert (run.user_id, run.conversation_id) == (OWNER, conversation.id)
        assert run.root_call_id.startswith("nullable-followup")
        assert run.metadata[EXECUTION_KIND_KEY] == ("background" if background else "foreground")
        await ExecutionService.record_agent_text_segment(
            conversation_id=conversation.id,
            call_id=run.root_call_id,
            parent_call_id=None,
            root_call_id=run.root_call_id,
            content="Nullable-run effect",
            seq=1,
            part_id=RealTestDataFactory.create_unique_id("nullable-effect"),
        )
        observed.append(run.id)
        return None

    await trigger_agent_follow_up(
        conversation_id=conversation.id,
        prompt="Continue the explicit fixture request.",
        seed_part_id=seed_part_id,
        trigger_type="goal_started",
        trigger_display="Goal started",
        call_id_prefix="nullable-followup",
        run_user_id=OWNER,
        background=background,
        prepare_prompt=scripted_turn,
    )
    assert len(observed) == 1
    assert await _run_status(observed[0]) == "completed"
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text("SELECT owner_id FROM conversation_root_turn_leases WHERE conversation_id=:id"),
                {"id": conversation.id},
            )
            is None
        )
        assert (
            await session.scalar(
                sa.text("SELECT COUNT(*) FROM conversation_parts WHERE conversation_id=:id AND part_type='user'"),
                {"id": conversation.id},
            )
            == 0
        )
