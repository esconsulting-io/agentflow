"""Receipts are consumed by any successful root run whose input history included their seq.

Background turns yield to foreground runs by deferring their durable job.
Only the provider SDK is substituted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import timedelta
import os
import re
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store, outbox_service
from agentflow_core.agents import root_agent_follow_up_service
from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.batch import async_job_recovery, background_follow_up, background_follow_up_jobs, job_store
from agentflow_core.chat_runs.agent_chat_runtime import start_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.child_notice_receipts import unconsumed_receipt_seqs
from agentflow_core.database.connection import get_database
from agentflow_core.database.outbox_contract import (
    HANDLER_RECORD_LLM_REQUEST_SNAPSHOT,
    HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
)
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution_contract import (
    HANDLER_COMPLETE_EXECUTION_PART,
    HANDLER_RECORD_AGENT_REASONING_SEGMENT,
)
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.outbox_service import enqueue_outbox
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.conftest import (
    CompletionIntent,
    assign_calculator,
    create_completed_sub_agent_source,
    provider_user_text,
)
from tests.integration.test_background_completion_follow_up_recovery import poll_then_crash, run_queued_jobs
from tests.integration.test_chat_turn_admission import _post, chat  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]

# The protected saves a root turn applies in the background. Its streamed text is applied before the turn continues.
BACKGROUND_SAVES = sorted(
    [HANDLER_COMPLETE_EXECUTION_PART, HANDLER_RECORD_AGENT_REASONING_SEGMENT, HANDLER_RECORD_LLM_REQUEST_SNAPSHOT]
)


async def queue_follow_up(state: CompletionIntent, payload: dict) -> str:
    """Commit the follow-up job; this process dies before dispatch, so only the worker runs it."""
    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, payload, apply_inline=False)
    assert await poll_then_crash(state) == 1
    job_id = background_follow_up_jobs.background_follow_up_job_id(payload["job_id"])
    if (await job_store.get_status(job_id))["status"] == "processing":
        await recover_dead_claim(job_id, state)
    return job_id


async def recover_dead_claim(job_id: str, state: CompletionIntent) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE id=:id"), {"id": job_id}
        )
        await session.commit()
    assert await async_job_recovery.recover_stale_async_jobs(tenant_id=state.tenant) == 1


async def make_runnable(job_id: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:id"), {"id": job_id})
        await session.commit()


async def start_foreground_run(state: CompletionIntent, label: str) -> str:
    with bound_scope_partition(state.partition):
        return await start_conversation_run(
            conversation_id=state.cid,
            message_id=f"{label}_message",
            root_call_id=f"{label}_root",
            user_id=state.owner,
            agent_id=state.agent_id,
            stream=False,
            origin_type="user_chat",
            execution_kind="foreground",
        )


async def unconsumed(state: CompletionIntent) -> frozenset[int]:
    with bound_scope_partition(state.partition):
        conversation = await ConversationService.get_conversation(state.cid)
    return unconsumed_receipt_seqs(conversation.metadata)


async def receipt(state: CompletionIntent, source_job_id: str):
    with bound_scope_partition(state.partition):
        return await ConversationService.get_conversation_part(
            background_follow_up.background_follow_up_seed_part_id(source_job_id)
        )


async def run_human_turn(state: CompletionIntent, run_id: str):
    """A root run that is not a follow-up: the stand-in for the admitted foreground chat turn."""
    set_full_context_fixture(bearer_token=None, tenant_id=state.tenant, user_id=state.owner, agent_id=state.agent_id)
    with bound_scope_partition(state.partition):
        run = await ConversationService.get_run(run_id)
        assert run is not None and run.conversation_id == state.cid and run.user_id == state.owner
        return await trigger_agent_follow_up(
            conversation_id=state.cid,
            root_call_id=run.root_call_id,
            prompt="What is the status?",
            seed_part_id=f"{run_id}_input",
            trigger_type="user_chat",
            trigger_display="User asked for status",
            call_id_prefix="foreground",
            conversation_run_id=run_id,
        )


async def test_active_root_reads_completed_peer_evidence_and_a_completion_seam_result(completion_intent):
    """A running root reads actual newly completed peer results before its decisions and final answer."""
    from agentflow_core.execution.root_turn_authority import detached_root_turn

    state = completion_intent
    await assign_calculator(state.agent_id)
    state.calculator_calls = {1}
    foreground = await start_foreground_run(state, "active_evidence")
    deliveries: list[str] = []
    source_jobs: list[str] = []

    async def complete_peer(finding: int) -> None:
        async def notify_from_worker() -> None:
            payload = await create_completed_sub_agent_source(state, finding=finding)
            source_jobs.append(payload["job_id"])
            deliveries.append(await queue_follow_up(state, payload))
            await run_queued_jobs(state)

        # A real worker owns its own context; it cannot inherit the active parent's lease/principal.
        with detached_root_turn():
            worker = asyncio.create_task(notify_from_worker())
        await worker

    async def peer_finished() -> None:
        await complete_peer(731)

    async def final_peer_finished() -> None:
        await complete_peer(947)

    state.on_call[1] = peer_finished
    state.on_call[2] = final_peer_finished
    result = await run_human_turn(state, foreground)

    assert result.error is None and not result.skipped
    second_input = str(state.provider_calls[1]["input"])
    assert re.search(r'"finding"\s*:\s*731\b', second_input)
    assert len(state.provider_calls) == 3
    final_input = str(state.provider_calls[2]["input"])
    assert re.search(r'"finding"\s*:\s*947\b', final_input)
    assert all("previous_response_id" not in call for call in state.provider_calls)
    assert "_child_notice_result" not in str(state.provider_calls)
    assert await unconsumed(state) == frozenset()
    for source_job, provider_call in zip(source_jobs, state.provider_calls[1:], strict=True):
        saved = await receipt(state, source_job)
        assert saved is not None
        assert provider_user_text(provider_call).count(saved.content) == 1

    calls_after_success = len(state.provider_calls)
    # One poll can dispatch both receipts: the loser correctly defers at the lease.
    # Drive at most one successful dispatch per receipt, independent of winner order.
    for _ in deliveries:
        queued = []
        for job_id in deliveries:
            status = (await job_store.get_status(job_id))["status"]
            assert status in {"queued", "completed"}
            if status == "queued":
                queued.append(job_id)
        if not queued:
            break
        for job_id in queued:
            await make_runnable(job_id)
        await run_queued_jobs(state)
    assert len(state.provider_calls) == calls_after_success
    assert {job_id: (await job_store.get_status(job_id))["status"] for job_id in deliveries} == dict.fromkeys(
        deliveries, "completed"
    )


async def test_admitted_foreground_run_defers_the_job_without_spending_attempts(completion_intent):
    """Fails if a background turn waits for, races or fails against an admitted foreground run."""
    state = completion_intent
    foreground = await start_foreground_run(state, "waiting_human")
    job_id = await queue_follow_up(state, state.payload)
    await make_runnable(job_id)
    db = await get_database()
    async with db.async_session_factory() as session:
        before_attempts = await session.scalar(
            sa.text("SELECT failed_attempts FROM batch_jobs WHERE id=:id"), {"id": job_id}
        )

    await run_queued_jobs(state)

    async with db.async_session_factory() as session:
        job = (
            await session.execute(
                sa.text("SELECT status, run_after, failed_attempts FROM batch_jobs WHERE id=:id"), {"id": job_id}
            )
        ).one()
    assert job.status == "queued" and job.run_after is not None
    assert job.failed_attempts == before_attempts
    assert state.provider_calls == []
    saved = await receipt(state, state.source_id)
    assert saved is not None
    assert await unconsumed(state) == {saved.seq}

    await ConversationService.finalize_run(foreground, status="completed")
    await make_runnable(job_id)
    await run_queued_jobs(state)
    assert (await job_store.get_status(job_id))["status"] == "completed"
    assert len(state.provider_calls) == 1


async def test_foreground_admitted_mid_turn_consumes_the_receipt_and_the_rerun_is_skipped(completion_intent):
    """Fails if a yielded receipt is lost, delivered twice, or consumed without a successful run."""
    state = completion_intent
    await assign_calculator(state.agent_id)
    state.calculator_calls = {1}
    foreground: list[str] = []

    async def admit_human() -> None:
        foreground.append(await start_foreground_run(state, "mid_turn_human"))

    state.on_call[1] = admit_human
    job_id = await queue_follow_up(state, state.payload)

    await run_queued_jobs(state)

    # The background turn made one model call, then yielded before its next one.
    assert len(state.provider_calls) == 1
    job = await job_store.get_status(job_id)
    assert job["status"] == "queued"
    saved = await receipt(state, state.source_id)
    assert saved is not None
    assert await unconsumed(state) == {saved.seq}
    async with (await get_database()).async_session_factory() as session:
        attempt_root = (
            await session.execute(
                sa.text(
                    "SELECT root_call_id FROM conversation_runs WHERE conversation_id=:id "
                    "AND extra_metadata->>'source'='follow_up' "
                    "AND extra_metadata->>'execution_kind'='background'"
                ),
                {"id": state.cid},
            )
        ).scalar_one()
    assert attempt_root != saved.root_call_id
    with bound_scope_partition(state.partition):
        yielded = await ConversationService.get_conversation_parts(state.cid, root_call_id=attempt_root)
    # The immutable receipt belongs to its source; the yielded attempt owns only its execution parts.
    assert [part.part_type for part in [saved, *yielded]] == ["user", "tool_request", "tool_response"]
    assert all(part.error_info is None for part in [saved, *yielded])

    # The human turn's input history holds the receipt verbatim; its success consumes it.
    result = await run_human_turn(state, foreground[0])
    assert result.error is None and not result.skipped
    assert saved.content in provider_user_text(state.provider_calls[-1])
    assert await unconsumed(state) == frozenset()
    calls_after_human_turn = len(state.provider_calls)

    await make_runnable(job_id)
    await run_queued_jobs(state)
    job = await job_store.get_status(job_id)
    assert job["status"] == "completed"
    assert len(state.provider_calls) == calls_after_human_turn


async def test_failed_root_run_does_not_consume_its_receipt(completion_intent):
    """Fails if a receipt is consumed by a run that did not complete successfully."""
    state = completion_intent

    async def provider_rejects() -> None:
        raise ValueError("Controlled SDK failure before output")

    state.on_call[1] = provider_rejects
    job_id = await queue_follow_up(state, state.payload)
    await run_queued_jobs(state)

    saved = await receipt(state, state.source_id)
    assert saved is not None
    assert await unconsumed(state) == {saved.seq}
    assert (await job_store.get_status(job_id))["status"] == "queued"

    await make_runnable(job_id)
    await run_queued_jobs(state)
    assert (await job_store.get_status(job_id))["status"] == "completed"
    assert saved.content in provider_user_text(state.provider_calls[-1])
    assert await unconsumed(state) == frozenset()


async def test_one_successful_turn_consumes_every_receipt_in_its_input(completion_intent, monkeypatch):
    """Each receipt reaches provider input once, including one saved after lease acquisition."""
    from agentflow_core.agents import root_agent_follow_up_service as follow_up
    from agentflow_core.database.job_control.root_turn_authority import current_root_turn
    from agentflow_core.execution.root_turn_authority import detached_root_turn

    state = completion_intent
    await assign_calculator(state.agent_id)
    second_payload = await create_completed_sub_agent_source(state, finding=23)
    state.calculator_calls = {1}
    foreground: list[str] = []

    async def admit_human() -> None:
        foreground.append(await start_foreground_run(state, "coalescing_human"))

    state.on_call[1] = admit_human
    first_job = await queue_follow_up(state, state.payload)
    await run_queued_jobs(state)
    first = await receipt(state, state.source_id)
    assert first is not None
    await ConversationService.finalize_run(foreground[0], status="completed")

    second_job = await queue_follow_up(state, second_payload)
    await make_runnable(first_job)
    # The second completion's turn holds the first receipt in history and its own as input.
    worker_calls = len(state.provider_calls)
    await make_runnable(second_job)
    db = await get_database()
    async with db.async_session_factory() as session:
        # Run the second job alone first.
        await session.execute(
            sa.text("UPDATE batch_jobs SET run_after=NOW()+INTERVAL '1 hour' WHERE id=:id"), {"id": first_job}
        )
        await session.commit()
    late_payloads: list[dict] = []
    late_jobs: list[str] = []
    create_agent = follow_up.AgentFactory.create_from_db

    async def receipt_arrives_before_history_rebuild(*args, **kwargs):
        # The follow-up turn builds its agent under the lease, before it reserves
        # its seed and rebuilds history.
        if not late_jobs and current_root_turn() is not None:

            async def notify_from_worker():
                payload = await create_completed_sub_agent_source(state, finding=37)
                late_payloads.append(payload)
                late_jobs.append(await queue_follow_up(state, payload))
                await run_queued_jobs(state)

            # The lease's pending set precedes this durable arrival, but the
            # upcoming history rebuild already contains its canonical receipt.
            with detached_root_turn():
                worker = asyncio.create_task(notify_from_worker())
            await worker
        return await create_agent(*args, **kwargs)

    monkeypatch.setattr(follow_up.AgentFactory, "create_from_db", receipt_arrives_before_history_rebuild)
    await run_queued_jobs(state)
    assert len(state.provider_calls) == worker_calls + 1
    second = await receipt(state, second_payload["job_id"])
    wire = provider_user_text(state.provider_calls[-1])
    late = await receipt(state, late_payloads[0]["job_id"])
    assert late is not None
    for saved in (first, second, late):
        assert wire.count(saved.content) == 1
    assert await unconsumed(state) == frozenset()

    # Replay each consumed job independently; concurrent claims may correctly
    # defer on each other's root lease even though neither needs a model call.
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET run_after=NOW()+INTERVAL '1 hour' WHERE id=ANY(:ids)"),
            {"ids": [first_job, *late_jobs]},
        )
        await session.commit()
    for job_id in (first_job, *late_jobs):
        await make_runnable(job_id)
        await run_queued_jobs(state)
        assert (await job_store.get_status(job_id))["status"] == "completed"
    assert len(state.provider_calls) == worker_calls + 1


async def test_successful_chat_turn_consumes_the_receipts_in_its_input(chat, monkeypatch):  # noqa: F811
    """Fails if a foreground /chat turn that read a receipt leaves it pending, so the rerun would repeat it."""
    from agentflow_core.budget.funder_runtime import close_funder_runtime, start_funder_runtime
    from agentflow_core.config import settings as config_settings
    from agentflow_core.utils import redis_pool

    redis_url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", redis_url)
    monkeypatch.setattr("agentflow_core.llm.counter_redis.REDIS_URL", redis_url)
    redis_pool.reset_shared_redis()
    await close_funder_runtime()
    await start_funder_runtime()
    inputs: list[dict] = []

    async def provider(**kwargs):
        inputs.append(kwargs)

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_{uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Done.")
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    client, agent_id, conversation_id = chat
    try:
        seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        receipt_part = await ConversationService.add_user_message_part(
            conversation_id=conversation_id,
            content="Undelivered child result: supported finding 41.",
            seq=seq,
            part_id=f"msg_bg_{uuid4().hex}",
            root_call_id=f"agent_bg_follow_up_{uuid4().hex}",
            extra_metadata={"ui_hidden": True, "child_notice_receipt": True},
        )
        conversation = await ConversationService.get_conversation(conversation_id)
        assert unconsumed_receipt_seqs(conversation.metadata) == {receipt_part.seq}

        response = await _post(client, agent_id, conversation_id, f"up_{uuid4().hex[:12]}", stream=False)

        assert response.status_code == 200, response.text
        assert receipt_part.content in provider_user_text(inputs[-1])
        conversation = await ConversationService.get_conversation(conversation_id)
        assert unconsumed_receipt_seqs(conversation.metadata) == frozenset()
    finally:
        await close_funder_runtime()
        await redis_pool.close_shared_redis()


async def test_yielded_background_turn_settles_its_run_without_failure(completion_intent):
    """Fails if a deliberate yield records a failed run or consumes the receipt it was delivering."""
    state = completion_intent
    await assign_calculator(state.agent_id)
    state.calculator_calls = {1}
    foreground: list[str] = []

    async def admit_human() -> None:
        foreground.append(await start_foreground_run(state, "yield_human"))

    state.on_call[1] = admit_human
    seed_id = f"msg_bg_yield_{uuid4().hex}"
    with bound_scope_partition(state.partition):
        background_run = await start_conversation_run(
            conversation_id=state.cid,
            message_id=seed_id,
            root_call_id=f"agent_bg_follow_up_{uuid4().hex}",
            user_id=state.owner,
            agent_id=state.agent_id,
            stream=False,
            origin_type="background_sub_agent",
            execution_kind="background",
        )
        run = await ConversationService.get_run(background_run)
        with pytest.raises(BackgroundTurnDeferred):
            await trigger_agent_follow_up(
                conversation_id=state.cid,
                prompt="A background result is ready.",
                seed_part_id=seed_id,
                trigger_type="background_sub_agent",
                trigger_display="Background sub-agent completed",
                call_id_prefix="agent_bg_follow_up",
                root_call_id=run.root_call_id,
                conversation_run_id=background_run,
                background=True,
                receipt=True,
            )
        settled = await ConversationService.get_run(background_run)
        seed = await ConversationService.get_conversation_part(seed_id)

    assert len(state.provider_calls) == 1
    assert (settled.status, settled.error_info) == ("cancelled", None)
    assert await unconsumed(state) == {seed.seq}


@dataclass
class HeldYield:
    """A yielded background turn whose transcript saves could not land before it began to settle."""

    foreground_run_id: str
    root_call_id: str
    settled_status: str
    held: list[str]
    unsaved: list[tuple[str, str]]


async def yield_with_held_saves(
    state: CompletionIntent,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before_release: Callable[[str], Awaitable[None]] | None = None,
) -> HeldYield:
    """Run a background turn that yields while every transcript save it committed is still unapplied.

    The saves stay held until the yield reaches settlement. A settlement that does not wait for them finishes first,
    so the saves then meet a settled run on every execution.
    """
    await assign_calculator(state.agent_id)
    state.calculator_calls = {1}
    state.calculator_preamble = ("Multiplying first.", "Let me calculate.")

    foreground: list[str] = []

    async def admit_human() -> None:
        foreground.append(await start_foreground_run(state, "held_save_human"))

    state.on_call[1] = admit_human
    yielded, released, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    settling = False
    held: list[str] = []
    fire_and_forget = outbox_service.fire_and_forget
    settle_after = root_agent_follow_up_service._RunSettlement.settle_after
    settle_run = root_agent_follow_up_service.settle_conversation_run

    async def apply_when_released(apply: Coroutine[Any, Any, None]) -> None:
        await yielded.wait()
        if settling:
            await settled.wait()
        await released.wait()
        await apply

    def schedule_apply(apply, *, description):
        handler = next((name for name in BACKGROUND_SAVES if description == f"outbox.apply_inline[{name}]"), None)
        if handler is not None and not yielded.is_set():
            held.append(handler)
            apply = apply_when_released(apply)
        return fire_and_forget(apply, description=description)

    async def observe_yield(settlement, exc):
        yielded.set()
        await settle_after(settlement, exc)

    async def observe_settlement(**kwargs):
        nonlocal settling
        settling = True
        try:
            return await settle_run(**kwargs)
        finally:
            settled.set()

    monkeypatch.setattr(outbox_service, "fire_and_forget", schedule_apply)
    monkeypatch.setattr(root_agent_follow_up_service._RunSettlement, "settle_after", observe_yield)
    monkeypatch.setattr(root_agent_follow_up_service, "settle_conversation_run", observe_settlement)

    root_call_id = f"agent_bg_follow_up_{uuid4().hex}"
    seed_id = f"msg_bg_yield_{uuid4().hex}"

    async def release_saves() -> None:
        await yielded.wait()
        if before_release is not None:
            run = await ConversationService.get_run_by_root_call_id(root_call_id)
            await before_release(run.id)
        released.set()

    with bound_scope_partition(state.partition):
        with detached_root_turn():
            release = asyncio.create_task(release_saves())
        with pytest.raises(BackgroundTurnDeferred):
            await trigger_agent_follow_up(
                conversation_id=state.cid,
                prompt="A background result is ready.",
                seed_part_id=seed_id,
                trigger_type="background_sub_agent",
                trigger_display="Background sub-agent completed",
                call_id_prefix="agent_bg_follow_up",
                root_call_id=root_call_id,
                background=True,
                receipt=True,
            )
        await release
        run = await ConversationService.get_run_by_root_call_id(root_call_id)
    await drain_background_tasks(timeout=10)
    async with (await get_database()).async_session_factory() as session:
        unsaved = (
            await session.execute(
                sa.text("SELECT handler, state FROM persistence_outbox WHERE payload->'writer'->>'run_id'=:id"),
                {"id": run.id},
            )
        ).all()
    return HeldYield(foreground[0], root_call_id, run.status, sorted(held), sorted(tuple(row) for row in unsaved))


async def test_a_yield_keeps_the_saves_it_committed_before_the_foreground_turn_reads_them(
    completion_intent, monkeypatch
):
    """Fails if a yield settles its run while a tool result, reasoning or request snapshot save is still unapplied."""
    state = completion_intent

    turn = await yield_with_held_saves(state, monkeypatch)

    assert turn.held == BACKGROUND_SAVES
    assert turn.unsaved == []
    assert turn.settled_status == "cancelled"
    with bound_scope_partition(state.partition):
        parts = await ConversationService.get_conversation_parts(state.cid, root_call_id=turn.root_call_id)
    assert sorted(part.part_type for part in parts) == [
        "agent_reasoning",
        "agent_text",
        "tool_request",
        "tool_response",
        "user",
    ]
    assert all(part.error_info is None for part in parts)

    result = await run_human_turn(state, turn.foreground_run_id)
    assert result.error is None and not result.skipped
    outputs = [
        item["output"] for item in state.provider_calls[1]["input"] if item.get("type") == "function_call_output"
    ]
    assert outputs.count('"Result: 42"') == 1


@pytest.mark.parametrize("ended_by", ["person_stop", "lost_lease"])
async def test_a_yield_does_not_save_for_a_stopped_run_or_a_lost_lease(completion_intent, monkeypatch, ended_by):
    """Fails if a yield's held saves land after a person cancelled the run or another owner took its lease."""
    state = completion_intent

    async def end_ownership(run_id: str) -> None:
        if ended_by == "person_stop":
            stopped = await ConversationService.finalize_run(run_id, status="cancelled")
            assert stopped is not None and stopped.status == "cancelled"
            return
        async with (await get_database()).async_session_factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE conversation_root_turn_leases SET owner_id=gen_random_uuid(), generation=generation+1 "
                    "WHERE conversation_id=:id"
                ),
                {"id": state.cid},
            )
            await session.commit()

    turn = await yield_with_held_saves(state, monkeypatch, before_release=end_ownership)

    assert turn.held == BACKGROUND_SAVES
    assert turn.unsaved == [(handler, "terminal") for handler in BACKGROUND_SAVES]
    with bound_scope_partition(state.partition):
        parts = await ConversationService.get_conversation_parts(state.cid, root_call_id=turn.root_call_id)
    assert sorted(part.part_type for part in parts) == ["agent_text", "tool_request", "user"]


async def test_a_yielded_logical_goal_turn_retries_with_a_new_run_and_one_budget_entry(completion_intent):
    """A foreground interruption must not strand the immutable run or replay an already-completed seed."""
    from agentflow_core.utils.datetime_utils import utc_now_aware
    from tests.integration.tools.background_children import count_database_statements

    state = completion_intent
    await assign_calculator(state.agent_id)
    state.calculator_calls = {1}
    foreground = []

    async def admit_human():
        foreground.append(await start_foreground_run(state, "goal_interruption"))

    state.on_call[1] = admit_human
    logical_root = f"goal_progress_{uuid4().hex}"
    seed = f"msg_goal_{uuid4().hex}"

    async def attempt():
        with bound_scope_partition(state.partition):
            return await trigger_agent_follow_up(
                conversation_id=state.cid,
                prompt="Continue this logical goal.",
                seed_part_id=seed,
                trigger_type="goal_progress",
                trigger_display="Continuing goal",
                call_id_prefix="goal_progress",
                root_call_id=logical_root,
                run_user_id=state.owner,
                background=True,
                run_on_incomplete_duplicate_seed=True,
            )

    with pytest.raises(BackgroundTurnDeferred):
        await attempt()
    first = await ConversationService.get_run_by_root_call_id(logical_root)
    assert first is not None and first.status == "cancelled"
    assert len(state.provider_calls) == 1
    cutoff = utc_now_aware() - timedelta(hours=24)
    async with count_database_statements() as before_statements:
        before = await ConversationService.count_goal_background_turns(
            state.cid, since=cutoff, exclude_root_call_id="other"
        )
    assert before["total_count"] == before["daily_count"] == 1

    await ConversationService.finalize_run(foreground[0], status="completed")
    state.on_call.clear()
    result = await attempt()
    assert not result.failed and not result.skipped
    assert result.root_call_id != logical_root
    second = await ConversationService.get_run_by_root_call_id(result.root_call_id)
    assert second is not None and second.status == "completed" and second.message_id == seed
    assert (await ConversationService.get_run(first.id)).status == "cancelled"
    assert len(state.provider_calls) == 2

    repeated = await attempt()
    assert repeated.skipped and repeated.root_call_id == result.root_call_id
    assert len(state.provider_calls) == 2
    async with count_database_statements() as after_statements:
        after = await ConversationService.count_goal_background_turns(
            state.cid, since=cutoff, exclude_root_call_id="other"
        )
    assert after["total_count"] == after["daily_count"] == 1
    assert len(before_statements) == len(after_statements) == 1
    excluded = await ConversationService.count_goal_background_turns(
        state.cid, since=cutoff, exclude_root_call_id=logical_root, exclude_seed_part_id=seed
    )
    assert excluded["total_count"] == 0
    with bound_scope_partition(state.partition):
        parts = await ConversationService.get_conversation_parts(state.cid)
    assert len([part for part in parts if part.id == seed]) == 1
