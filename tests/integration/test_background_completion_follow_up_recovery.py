"""Completion intents survive a cold outbox worker, a lost dispatch and a dead claim.

Only the provider SDK is substituted: outbox transactions, the batch worker,
stale-claim recovery, the root-turn lease and Agent.run use their real paths.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.batch import background_follow_up, job_store
from framework.context.tool_context import clear_context
from framework.database.base import ConversationPartData
from framework.database.connection import get_current_tenant, get_database, set_current_tenant
from framework.execution.runtime_partition import bound_scope_partition
from framework.services import background_follow_up_jobs
from framework.services.child_notice_receipts import unconsumed_receipt_seqs
from framework.services.conversation_service import ConversationService
from framework.services.outbox_handlers import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from framework.services.outbox_service import enqueue_outbox
from framework.utils import async_tasks
from framework.utils.async_tasks import drain_background_tasks
from framework.workers.batch_worker import BatchJobWorker
from framework.workers.outbox_worker import poll_tenant
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.integration.conftest import CompletionIntent, provider_user_text

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]


async def outbox_row(outbox_id: str) -> dict | None:
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            (
                await session.execute(
                    sa.text("SELECT payload, attempts, last_error FROM persistence_outbox WHERE id=CAST(:id AS uuid)"),
                    {"id": outbox_id},
                )
            )
            .mappings()
            .first()
        )
    return dict(row) if row else None


async def cold_poll(state: CompletionIntent) -> int:
    clear_context()
    processed = await poll_tenant(state.tenant)
    set_current_tenant(state.tenant)
    return processed


async def poll_then_crash(state: CompletionIntent) -> int:
    """Apply outbox rows, then lose this process before its post-commit dispatch can finish."""
    before = set(async_tasks._background_tasks)
    processed = await cold_poll(state)
    dispatches = [task for task in async_tasks._background_tasks - before if not task.done()]
    for task in dispatches:
        task.cancel()
    await asyncio.gather(*dispatches, return_exceptions=True)
    set_current_tenant(state.tenant)
    return processed


async def run_queued_jobs(state: CompletionIntent) -> None:
    worker = BatchJobWorker(tenant=state.tenant)
    try:
        await worker.poll()
        tasks = tuple(worker._async_job_tasks.values())
        assert tasks, "the worker must pick up the queued follow-up"
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
    finally:
        await worker.shutdown_background_tasks()
    set_current_tenant(state.tenant)


async def recover_dead_claim(state: CompletionIntent, job_id: str) -> None:
    """The process that claimed the follow-up died holding its short claim; stale recovery requeues it."""
    if (await job_store.get_status(job_id))["status"] == "queued":
        assert await job_store.mark_processing(job_id) is not None
    claimed = await job_store.get_status(job_id)
    assert claimed["status"] == "processing"
    assert (claimed["lease_expires_at"] - claimed["started_at"]).total_seconds() == pytest.approx(90, abs=1)
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE id=:id"), {"id": job_id}
        )
        await session.commit()
    assert await job_store.recover_stale_async_jobs(tenant_id=state.tenant) == 1
    assert (await job_store.get_status(job_id))["status"] == "queued"


async def source_parts(state: CompletionIntent) -> dict:
    db = await get_database()
    parts = await db.get_parts_by_call_id(state.call_id)
    return {part.id: (part.status, part.output_data) for part in parts}


async def conversation_metadata(state: CompletionIntent) -> dict:
    with bound_scope_partition(state.partition):
        conversation = await ConversationService.get_conversation(state.cid)
    return conversation.metadata


async def test_cold_outbox_commits_a_job_and_a_dead_claim_recovers_once(completion_intent):
    """Fails if a completion runs inside the outbox, a dead claim is lost, or a replay delivers twice."""
    state = completion_intent
    row_id = await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, state.payload, apply_inline=False)

    # The cold worker commits the job with the outbox acknowledgement, then dies.
    assert await poll_then_crash(state) == 1
    assert await outbox_row(row_id) is None
    assert state.provider_calls == []
    job_id = background_follow_up_jobs.background_follow_up_job_id(state.source_id)
    committed = await job_store.get_status(job_id)
    assert committed["created_by_user_id"] is None
    assert committed["metadata"]["config"]["user_id"] == state.owner
    assert committed["metadata"]["config"]["child_job_id"] == state.source_id
    assert committed["metadata"]["config"]["completion"]["result"] == {"finding": 17}

    # Whichever process claimed it died holding a short claim; recovery requeues it
    # without touching the source parts.
    original_parts = await source_parts(state)
    await recover_dead_claim(state, job_id)
    assert await source_parts(state) == original_parts

    await run_queued_jobs(state)
    assert (await job_store.get_status(job_id))["status"] == "completed"
    assert len(state.provider_calls) == 1
    seed_id = background_follow_up.background_follow_up_seed_part_id(state.source_id)
    with bound_scope_partition(state.partition):
        seed = await ConversationService.get_conversation_part(seed_id)
        texts = [
            part.content
            for part in await ConversationService.get_conversation_parts(state.cid, parent_call_id=None)
            if part.part_type == "agent_text"
        ]
    assert seed.extra_metadata["child_notice_receipt"] is True
    assert texts == ["Supported finding: 17."]
    # The successful run's input held the receipt, so it is consumed.
    assert unconsumed_receipt_seqs(await conversation_metadata(state)) == frozenset()

    # A replayed intent finds its committed job and never runs the model again.
    duplicate = await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, state.payload, apply_inline=False)
    assert await cold_poll(state) == 1
    assert await outbox_row(duplicate) is None
    await drain_background_tasks(timeout=10)
    assert len(state.provider_calls) == 1


@pytest.mark.parametrize(
    "corruption",
    [
        {"conversation_id": " padded"},
        {"success": "yes"},
        {"role": "manager"},
        {"tool_call_id": ""},
    ],
)
async def test_malformed_completion_intent_is_rejected_at_enqueue(completion_intent, corruption):
    """Fails if a malformed intent creates a job instead of failing its outbox row."""
    state = completion_intent
    row_id = await enqueue_outbox(
        HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, {**state.payload, **corruption}, apply_inline=False
    )
    try:
        assert await cold_poll(state) == 0
        row = await outbox_row(row_id)
        assert row is not None and row["attempts"] == 1 and row["last_error"]
        job_id = background_follow_up_jobs.background_follow_up_job_id(state.source_id)
        assert await job_store.get_status(job_id) is None
        assert state.provider_calls == []
    finally:
        # The parked row may no longer carry this conversation's id, so the fixture's
        # per-conversation cleanup cannot find it; the shared processing database outlives the test.
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM persistence_outbox WHERE id=CAST(:id AS uuid)"), {"id": row_id})
            await session.commit()


async def test_source_that_lost_its_owner_never_reaches_the_model(completion_intent):
    """Fails if a follow-up runs after its source job stopped belonging to the conversation's editor."""
    state = completion_intent
    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, state.payload, apply_inline=False)
    assert await poll_then_crash(state) == 1
    job_id = background_follow_up_jobs.background_follow_up_job_id(state.source_id)
    await recover_dead_claim(state, job_id)
    db = await get_database()
    async with db.async_session_factory() as session:
        # The conversation moved to another owner and every grant was revoked.
        await session.execute(
            sa.text("UPDATE conversations SET owner_user_id='someone-else' WHERE id=:id"), {"id": state.cid}
        )
        await session.execute(
            sa.text("UPDATE conversation_grants SET revoked_at=NOW() WHERE conversation_id=:id"), {"id": state.cid}
        )
        await session.commit()

    for _attempt in range(3):
        async with db.async_session_factory() as session:
            await session.execute(sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:id"), {"id": job_id})
            await session.commit()
        await run_queued_jobs(state)
    job = await job_store.get_status(job_id)
    assert job["status"] == "failed"
    assert "no longer owned" in job["error"]
    assert state.provider_calls == []
    with bound_scope_partition(state.partition):
        assert (
            await ConversationService.get_conversation_part(
                background_follow_up.background_follow_up_seed_part_id(state.source_id)
            )
            is None
        )


@pytest.mark.parametrize("answer_state", ["pending", "completed", "legacy_completed_at", "wrong_root"])
async def test_seed_persisted_on_main_reruns_until_it_has_a_completed_answer(completion_intent, answer_state):
    """The actual pre-receipt seed upgrades once; an already-completed answer never reruns."""
    answered = answer_state in {"completed", "legacy_completed_at"}
    state = completion_intent
    seed_id = background_follow_up.background_follow_up_seed_part_id(state.source_id)
    with bound_scope_partition(state.partition):
        seq = await ConversationService.reserve_conversation_part_seq_block(state.cid, block_size=2)
        await ConversationService.add_user_message_part(
            conversation_id=state.cid,
            content="A non-blocking sub-agent call you initiated has finished.",
            seq=seq,
            part_id=seed_id,
            root_call_id="foreign_root"
            if answer_state == "wrong_root"
            else background_follow_up.background_follow_up_call_id(state.source_id),
            extra_metadata={
                "ui_hidden": True,
                "trigger_type": "background_sub_agent",
                "trigger_display": state.payload["trigger_display"],
            },
        )
        if answered:
            from framework.utils.datetime_utils import utc_now_naive

            answered_at = utc_now_naive()
            await insert_historical_conversation_parts(
                ConversationPartData(
                    id=f"seg_{uuid4().hex[:12]}",
                    conversation_id=state.cid,
                    part_type="agent_text",
                    call_id=background_follow_up.background_follow_up_call_id(state.source_id),
                    parent_call_id=None,
                    root_call_id=background_follow_up.background_follow_up_call_id(state.source_id),
                    content="Previously delivered supported finding: 17.",
                    seq=seq + 1,
                    extra_metadata={"final_response": True},
                    status="completed" if answer_state == "completed" else None,
                    started_at=answered_at,
                    completed_at=answered_at,
                )
            )
    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, state.payload, apply_inline=False)
    assert await cold_poll(state) == 1
    await drain_background_tasks(timeout=30)

    job_id = background_follow_up_jobs.background_follow_up_job_id(state.source_id)
    if answer_state == "wrong_root":
        assert (await job_store.get_status(job_id))["status"] == "queued"
        assert state.provider_calls == []
        with bound_scope_partition(state.partition):
            unchanged = await ConversationService.get_conversation_part(seed_id)
        assert "child_notice_receipt" not in unchanged.extra_metadata
        assert unconsumed_receipt_seqs(await conversation_metadata(state)) == frozenset()
        return
    assert (await job_store.get_status(job_id))["status"] == "completed"
    assert len(state.provider_calls) == int(not answered)
    if not answered:
        assert "A non-blocking sub-agent call you initiated has finished." in provider_user_text(
            state.provider_calls[0]
        )
    with bound_scope_partition(state.partition):
        upgraded = await ConversationService.get_conversation_part(seed_id)
    assert upgraded.extra_metadata["child_notice_receipt"] is True
    assert upgraded.extra_metadata["task_id"] == state.source_id
    assert f"- task_id: {state.source_id}" in upgraded.content
    assert f"- call_id: {state.call_id}" in upgraded.content
    assert unconsumed_receipt_seqs(await conversation_metadata(state)) == frozenset()

    # Its answer now exists, so a replayed intent's job is skipped.
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": job_id})
        await session.commit()
    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, state.payload, apply_inline=False)
    assert await cold_poll(state) == 1
    await drain_background_tasks(timeout=30)
    assert (await job_store.get_status(job_id))["status"] == "completed"
    assert len(state.provider_calls) == int(not answered)


@pytest.fixture
async def goal_runtime_catalog(processing_tool_catalog):
    """An active-goal run requires the catalog's goal tools and the ``goal-management`` skill."""
    from framework.bootstrap.tenant_bootstrap import _sync_resource_catalog

    await _sync_resource_catalog(await get_database(), get_current_tenant())


async def test_goal_review_and_enforcement_run_under_the_root_turn(
    completion_intent, goal_runtime_catalog, monkeypatch
):
    """Fails if the active goal's review or contract enforcement runs after the root turn is released."""
    from framework.budget.context import BudgetContext, BudgetSubject
    from framework.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY, goal_budget_context_payload
    from framework.goals.models import GoalCreate
    from framework.services import goal_turn_contract, goal_turn_review
    from framework.services.conversation_root_turn_service import current_root_turn
    from framework.services.goal_service import GoalService

    state = completion_intent
    budget = BudgetContext(
        provider="default",
        funder_subject=BudgetSubject(provider="default", subject_type="tenant", subject_id=uuid4().hex),
    )
    with bound_scope_partition(state.partition):
        goal = await GoalService.create_goal(
            GoalCreate(
                conversation_id=state.cid,
                objective="Report the supported finding",
                created_by_user_id=state.owner,
                actor_type="user",
                actor_id=state.owner,
                metadata={GOAL_BUDGET_CONTEXT_METADATA_KEY: goal_budget_context_payload(budget)},
            )
        )
    observed: list[tuple[str, str | None]] = []
    real_review = goal_turn_review.review_goal_turn_best_effort
    real_enforce = goal_turn_contract.enforce_goal_turn_contract

    # Pass-through observers: the real review and enforcement run unchanged.
    async def observe_review(**kwargs):
        lease = current_root_turn()
        observed.append(("review", lease.authority.conversation_id if lease is not None else None))
        return await real_review(**kwargs)

    async def observe_enforce(goal_id, root_call_id):
        lease = current_root_turn()
        observed.append(("enforce", lease.authority.conversation_id if lease is not None else None))
        return await real_enforce(goal_id, root_call_id)

    async def judge_unavailable(**_kwargs):
        raise TimeoutError("goal judge provider timed out")

    # The advisory judge is best-effort; its provider SDK is the only substitute.
    monkeypatch.setattr("framework.llm.litellm_service._litellm_any.acompletion", judge_unavailable)
    monkeypatch.setattr(goal_turn_review, "review_goal_turn_best_effort", observe_review)
    monkeypatch.setattr(goal_turn_contract, "enforce_goal_turn_contract", observe_enforce)

    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, state.payload, apply_inline=False)
    assert await cold_poll(state) == 1
    await drain_background_tasks(timeout=30)

    job_id = background_follow_up_jobs.background_follow_up_job_id(state.source_id)
    assert (await job_store.get_status(job_id))["status"] == "completed"
    assert observed == [("review", state.cid), ("enforce", state.cid)]
    assert goal.goal.conversation_id == state.cid
