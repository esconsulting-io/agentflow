"""A child's question reaches its root agent exactly once, even when a human turn intervenes.

The child publishes through the real ``message_parent`` tool; the outbox, wake
job, root-turn lease and Agent.run run for real. Only the provider SDK is
substituted.
"""

from __future__ import annotations

import asyncio
import re
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.child_message_wake_jobs import child_message_wake_job_id, child_message_wake_seed_part_id
from agentflow_core.agents.response_write_fences import standalone_conversation_writer
from agentflow_core.batch import job_store
from agentflow_core.bundled.tools.internal.message_parent import message_parent
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_call_store import ConversationCallStore
from agentflow_core.database.job_control import job_claim, job_identity
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.job_admission import JobMetadata
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.conftest import (
    CompletionIntent,
    assign_calculator,
    create_completed_sub_agent_source,
    provider_user_text,
)
from tests.integration.test_background_completion_coalescing import (
    make_runnable,
    queue_follow_up,
    run_human_turn,
    start_foreground_run,
    unconsumed,
)
from tests.integration.test_background_completion_follow_up_recovery import run_queued_jobs

pytestmark = [pytest.mark.integration, pytest.mark.database]

QUESTION = "Which fiscal year should the comparison use?"


async def running_child(state: CompletionIntent) -> tuple[str, job_claim.BatchJobOwnership, str]:
    """Admit a real child request under its parent, then retain its actual worker claim."""
    from agentflow_core.budget.providers import tenant_budget_context

    set_full_context_fixture(bearer_token=None, tenant_id=state.tenant, user_id=state.owner, agent_id=state.agent_id)
    call_id = f"question_child_{uuid.uuid4().hex}"
    job_id = job_identity.sub_agent_async_job_id(state.cid, call_id)
    with bound_scope_partition(state.partition):
        async with standalone_conversation_writer(
            conversation_id=state.cid,
            call_id=f"question_parent_{uuid.uuid4().hex}",
            parent_call_id=None,
            user_id=state.owner,
            message_id=None,
            agent_id=state.agent_id,
        ) as admitted:
            lease = current_root_turn()
            assert lease is not None and lease.root_call_id is not None
            root = lease.root_call_id
            seq = await conversation_part_store.reserve_conversation_part_seq_block(state.cid, block_size=1)
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=state.cid,
                tool_name=state.child_name,
                part_type="sub_agent_request",
                input_data={"message": "Ask the parent which fiscal year to use."},
                parent_call_id=root,
                root_call_id=root,
                seq=seq,
                status="queued",
            )
            await job_store.create_job(
                job_id,
                state.owner,
                [{"message": "Ask the parent which fiscal year to use."}],
                JobMetadata(
                    operation="sub_agent_async",
                    config={
                        "agent_id": state.agent_id,
                        "conversation_id": state.cid,
                        "tool_call_id": call_id,
                        "tool_name": state.child_name,
                        "parent_call_id": root,
                        "root_call_id": root,
                        "depth": 1,
                        "request_context": RuntimeContext(memory_enabled=True, background_task_id=job_id).to_payload(),
                    },
                    budget_context=tenant_budget_context(state.tenant).model_dump(mode="json", by_alias=True),
                    model_policy_overlay=None,
                    runtime_scope_snapshot=None,
                ),
            )
            if admitted is not None:
                assert await settle_conversation_run(run_id=admitted.id, status="completed") is None
        ownership = await job_store.mark_processing(job_id)
        assert ownership is not None
    return call_id, ownership, root


async def ask_parent(
    state: CompletionIntent,
    child_call_id: str,
    ownership: job_claim.BatchJobOwnership,
    root_call_id: str,
) -> dict:
    """The child's own ``message_parent`` call; adds the id of the message part it saved, if any."""
    set_full_context_fixture(bearer_token=None, tenant_id=state.tenant, user_id=state.owner, agent_id=state.agent_id)
    runtime = build_tool_runtime_context(
        call_id=f"message_parent_{child_call_id}",
        parent_call_id=child_call_id,
        root_call_id=root_call_id,
        conversation_id=state.cid,
        agent_id=state.agent_id,
        tenant_id=state.tenant,
        user_id=state.owner,
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DELEGATED,
            interactive_client=False,
            background_task_id=job_identity.sub_agent_async_job_id(state.cid, child_call_id),
        ),
    )
    with job_claim.job_claim_scope(ownership), detached_root_turn(), bound_scope_partition(state.partition):
        result = await message_parent(QUESTION, runtime=runtime)
        saved = [
            part
            for part in await ConversationCallStore(await get_database()).get_parts_by_call_id(child_call_id)
            if part.part_type == "agent_text" and part.extra_metadata.get("message_kind") == "child_agent_message"
        ]
    if saved:
        result["message_part_id"] = max(saved, key=lambda part: part.seq).id
    return result


async def wake_job(job_id: str, result: dict) -> dict:
    return await job_store.get_status(
        child_message_wake_job_id(child_job_id=job_id, message_part_id=result["message_part_id"])
    )


async def test_child_question_reaches_the_root_once_from_its_saved_part(completion_intent):
    """Fails if the wake copies the message, runs twice, or leaves its receipt unconsumed."""
    state = completion_intent
    child_call_id, ownership, root = await running_child(state)
    job_id = ownership.job_id

    result = await ask_parent(state, child_call_id, ownership, root)
    await drain_background_tasks(timeout=30)

    assert result["sent"] is True
    job = await wake_job(job_id, result)
    assert job["status"] == "completed"
    assert QUESTION not in str(job["metadata"])  # the job carries only the saved part's id
    assert job["metadata"]["config"]["message_part_id"] == result["message_part_id"]
    assert len(state.provider_calls) == 1
    wire = provider_user_text(state.provider_calls[0])
    assert wire.count(QUESTION) == 1
    assert "Handle this message as part of your conversation with the sender." in wire
    assert await unconsumed(state) == frozenset()


async def test_question_preempted_by_a_human_turn_is_read_by_that_turn_once(completion_intent):
    """Fails if a yielded question is lost, repeated in the next turn, or delivered again by its rerun."""
    state = completion_intent
    await assign_calculator(state.agent_id)
    child_call_id, ownership, root = await running_child(state)
    job_id = ownership.job_id
    state.calculator_calls = {1}
    foreground: list[str] = []

    async def admit_human() -> None:
        foreground.append(await start_foreground_run(state, "question_human"))

    state.on_call[1] = admit_human
    result = await ask_parent(state, child_call_id, ownership, root)
    await drain_background_tasks(timeout=30)

    assert len(state.provider_calls) == 1
    wake = await wake_job(job_id, result)
    assert wake["status"] == "queued"
    seq = (await ConversationService.get_conversation_part(result["message_part_id"])).seq
    with bound_scope_partition(state.partition):
        saved = await ConversationService.get_conversation_part(child_message_wake_seed_part_id(job_id, seq))
    assert saved is not None and QUESTION in saved.content

    human = await run_human_turn(state, foreground[0])
    assert human.error is None
    assert provider_user_text(state.provider_calls[-1]).count(QUESTION) == 1
    assert await unconsumed(state) == frozenset()
    calls = len(state.provider_calls)

    await make_runnable(wake["id"])
    await run_queued_jobs(state)
    assert (await job_store.get_status(wake["id"]))["status"] == "completed"
    assert len(state.provider_calls) == calls
    db = await get_database()
    async with db.async_session_factory() as session:
        attempts = await session.scalar(
            sa.text("SELECT failed_attempts FROM batch_jobs WHERE id=:id"), {"id": wake["id"]}
        )
    assert attempts == 0


async def test_active_root_prioritizes_a_child_question_over_a_peer_completion(completion_intent):
    """A question arriving during inference precedes peer evidence at the next decision, without another root turn."""
    from agentflow_core.execution.root_turn_authority import detached_root_turn

    state = completion_intent
    await assign_calculator(state.agent_id)
    state.calculator_calls = {1}
    foreground = await start_foreground_run(state, "active_question")
    deliveries: list[str] = []

    async def publish_notices() -> None:
        call_id, ownership, root = await running_child(state)
        job_id = ownership.job_id

        async def worker() -> None:
            payload = await create_completed_sub_agent_source(state, finding=731)
            deliveries.append(await queue_follow_up(state, payload))
            await run_queued_jobs(state)
            result = await ask_parent(state, call_id, ownership, root)
            await drain_background_tasks(timeout=30)
            assert result["sent"] is True
            deliveries.append((await wake_job(job_id, result))["id"])

        with detached_root_turn():
            task = asyncio.create_task(worker())
        await task

    state.on_call[1] = publish_notices
    result = await run_human_turn(state, foreground)

    assert result.error is None and not result.skipped
    assert len(state.provider_calls) == 2
    wire = provider_user_text(state.provider_calls[1])
    finding = re.search(r'"finding"\s*:\s*731\b', wire)
    assert finding is not None
    assert wire.count(QUESTION) == 1
    assert wire.index(QUESTION) < finding.start()
    assert "Handle this message as part of your conversation with the sender." in wire
    assert "previous_response_id" not in state.provider_calls[1]
    assert await unconsumed(state) == frozenset()
    for job_id in deliveries:
        await make_runnable(job_id)
        await run_queued_jobs(state)
        assert (await job_store.get_status(job_id))["status"] == "completed"
    assert len(state.provider_calls) == 2
