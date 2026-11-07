"""Nested child notices reach a live manager, and intents queued before managers waited still drain.

Real PostgreSQL, Redis, outbox, batch worker and root-turn lease; only the provider SDK is substituted.
"""

from __future__ import annotations

import json

import pytest
import sqlalchemy as sa

from framework.agents.manager_wait import _UNFINISHED_CHILDREN_SQL
from framework.batch.background_follow_up import build_background_completion_follow_up_payload
from framework.database.base import ConversationPartData
from framework.database.connection import get_async_session
from framework.database.migration_models import ConversationPart
from framework.execution.runtime_partition import bound_scope_partition
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_USER_STOPPED,
    build_execution_part_id,
    build_execution_response_part_id,
)
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.integration.conftest import CompletionIntent, provider_user_text
from tests.integration.test_background_completion_coalescing import queue_follow_up
from tests.integration.test_background_completion_follow_up_recovery import run_queued_jobs
from tests.integration.test_root_background_cancellation import background_child, statuses

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.sub_agents]


async def _settle(job_id: str, status: str) -> None:
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE batch_jobs SET status=CAST(:status AS text), completed_at=NOW() WHERE id=:id"),
            {"id": job_id, "status": status},
        )
        await session.commit()


async def nested_completion(state: CompletionIntent, *, manager: str, child: str) -> tuple[str, str, dict]:
    """A depth-2 child's persisted completion intent; returns (manager call, child job, payload)."""
    manager_call, manager_job = await background_child(
        state, status="processing" if manager == "processing" else "queued", follow_up_capable=True
    )
    if manager != "processing":
        await _settle(manager_job, manager)
    child_call, child_job = await background_child(
        state, parent_call_id=manager_call, depth=2, status="queued", follow_up_capable=True
    )
    await _settle(child_job, child)
    if child == "completed":
        with bound_scope_partition(state.partition):
            seq = await ConversationService.reserve_conversation_part_seq_block(state.cid, block_size=1)
            # The routing test starts from a completed pre-protocol business
            # transcript; it does not claim to execute or seal this child producer.
            request_id = build_execution_part_id(state.cid, child_call)
            request = await ConversationService.get_conversation_part(request_id, conversation_id=state.cid)
            assert request is not None and request.started_at is not None
            completed_at = utc_now_naive()
            duration_ms = int((completed_at - request.started_at).total_seconds() * 1000)
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.update(ConversationPart)
                    .where(ConversationPart.id == request_id)
                    .values(status="completed", completed_at=completed_at, duration_ms=duration_ms)
                )
            await insert_historical_conversation_parts(
                ConversationPartData(
                    id=build_execution_response_part_id(request_id),
                    conversation_id=state.cid,
                    part_type="sub_agent_response",
                    call_id=request.call_id,
                    parent_call_id=request.parent_call_id,
                    root_call_id=request.root_call_id,
                    tool_name=request.tool_name,
                    seq=seq,
                    status="completed",
                    output_data={"finding": "private descendant finding 23"},
                    started_at=completed_at,
                    completed_at=completed_at,
                    duration_ms=duration_ms,
                )
            )
    cancelled = child == "cancelled"
    payload = build_background_completion_follow_up_payload(
        job_id=child_job,
        conversation_id=state.cid,
        role="sub-agent",
        tool_name=state.child_name,
        tool_call_id=child_call,
        success=not cancelled,
        result=(
            {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}
            if cancelled
            else {"finding": "private descendant finding 23"}
        ),
        trigger_display="Background sub-agent cancelled" if cancelled else None,
    )
    return manager_call, child_job, payload


async def notice_owner(state: CompletionIntent, child_job: str) -> list[str | None]:
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text("SELECT parent_call_id FROM conversation_parts WHERE conversation_id=:cid AND id=:id"),
            {"cid": state.cid, "id": f"msg_bg_{child_job}"},
        )
    return list(rows.scalars())


async def test_nested_notice_reaches_its_live_manager_without_waking_the_root(completion_intent):
    """Fails if a nested completion wakes the root while its manager still runs."""
    state = completion_intent
    manager_call, child_job, payload = await nested_completion(state, manager="processing", child="completed")

    follow_up = await queue_follow_up(state, payload)
    await run_queued_jobs(state)

    assert await notice_owner(state, child_job) == [manager_call]
    assert (await statuses(follow_up))[follow_up] == "completed"
    assert state.provider_calls == []


async def test_nested_completion_queued_before_its_manager_finished_drains_to_the_root(completion_intent):
    """Fails if a nested completion whose manager already finished is dropped instead of reaching the root."""
    state = completion_intent
    _manager_call, child_job, payload = await nested_completion(state, manager="completed", child="completed")

    follow_up = await queue_follow_up(state, payload)
    await run_queued_jobs(state)

    assert await notice_owner(state, child_job) == [None]
    assert (await statuses(follow_up))[follow_up] == "completed"
    saved = await ConversationService.get_conversation_part(f"msg_bg_{child_job}")
    assert saved is not None
    assert "_child_notice_result" not in saved.extra_metadata
    assert "private descendant finding 23" not in json.dumps(saved.extra_metadata)
    assert len(state.provider_calls) == 1
    wire = provider_user_text(state.provider_calls[0])
    assert child_job in wire
    assert "private descendant finding 23" not in wire


async def test_cancelled_nested_child_of_a_finished_manager_wakes_no_one(completion_intent):
    """Fails if a late cancellation notice restarts a finished manager's conversation at the root."""
    state = completion_intent
    _manager_call, child_job, payload = await nested_completion(state, manager="cancelled", child="cancelled")

    follow_up = await queue_follow_up(state, payload)
    await run_queued_jobs(state)

    assert await notice_owner(state, child_job) == []
    assert (await statuses(follow_up))[follow_up] == "completed"
    assert state.provider_calls == []


async def test_manager_wait_reads_children_and_their_pending_notices_through_indexes(completion_intent):
    """Fails if the manager-wait poll scans batch_jobs or the outbox instead of using its indexes."""
    state = completion_intent
    manager_call, _manager_job = await background_child(state)
    await background_child(state, parent_call_id=manager_call, depth=2)
    async with get_async_session() as session, session.begin():
        await session.execute(sa.text("SET LOCAL enable_seqscan = off"))
        plan = await session.scalar(
            sa.text("EXPLAIN (FORMAT JSON) " + _UNFINISHED_CHILDREN_SQL.text),
            {"conversation_id": state.cid, "parent_call_id": manager_call},
        )
    indexes = {node for node in json.dumps(plan).split('"') if node.startswith("idx_")}
    assert {
        "idx_batch_jobs_delegated_children",
        "idx_batch_jobs_pending_root_wake",
        "idx_persistence_outbox_pending_root_wake",
    } <= indexes
