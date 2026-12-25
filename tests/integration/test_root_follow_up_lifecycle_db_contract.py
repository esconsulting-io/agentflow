"""A conversation stream stays live from a child's committed completion until its root turn settles.

Real outbox, jobs, root-turn lease and stream state; only the provider SDK is substituted.
"""

from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints.conversation_streams import (
    _build_conversation_stream_change_state,
    _build_conversation_stream_snapshot,
)
from agentflow_core.batch import background_follow_up
from agentflow_core.batch.background_follow_up_jobs import background_follow_up_job_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_recovery import PENDING_ROOT_WAKE_SQL
from agentflow_core.database.job_control import job_identity
from agentflow_core.database.outbox_contract import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.outbox_service import enqueue_outbox
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.conftest import CompletionIntent
from tests.integration.test_background_completion_follow_up_recovery import cold_poll

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def stream_state(state: CompletionIntent) -> tuple[bool, bool, dict]:
    set_full_context_fixture(bearer_token=None, tenant_id=state.tenant, user_id=state.owner, agent_id=state.agent_id)
    with bound_scope_partition(state.partition):
        change = await _build_conversation_stream_change_state(state.cid, state.owner)
        snapshot = await _build_conversation_stream_snapshot(state.cid, state.owner)
    return change["is_active"], snapshot["is_active"], snapshot


async def test_stream_stays_live_from_committed_intent_until_the_root_turn_settles(completion_intent):
    """Fails if a reconnecting client sees an idle conversation between a child's completion and its follow-up."""
    state = completion_intent
    assert (await stream_state(state))[:2] == (False, False)

    # A committed outbox intent, before any worker has seen it.
    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, state.payload, apply_inline=False)
    change_active, snapshot_active, snapshot = await stream_state(state)
    assert change_active and snapshot_active
    assert snapshot["cursor"]["pending_collaboration"] is True

    # The follow-up turn is generating: the run itself carries liveness, and the job stays pending.
    release = asyncio.Event()
    entered = asyncio.Event()

    actual_runs = []

    async def hold_generation() -> None:
        from agentflow_core.database.job_control.root_turn_authority import current_root_turn

        lease = current_root_turn()
        assert lease is not None and lease.run_id is not None
        # Internal wakes pass ownership explicitly; their persisted claim, rather
        # than an ambient child-worker context, keeps this actual job in flight.
        async with get_async_session() as session:
            job = (
                await session.execute(
                    sa.text(
                        "SELECT created_by_user_id, metadata, status, claim_token, claim_generation, "
                        "lease_expires_at > CURRENT_TIMESTAMP AS lease_live "
                        "FROM batch_jobs WHERE id=:id"
                    ),
                    {"id": background_follow_up_job_id(state.source_id)},
                )
            ).one()
        assert job.created_by_user_id is None
        assert job.metadata["operation"] == job_identity.BACKGROUND_FOLLOW_UP_OPERATION
        assert job.metadata["config"]["user_id"] == state.owner
        assert job.status == "processing" and job.claim_token is not None and job.lease_live is True
        run = await ConversationService.get_run(lease.run_id)
        assert run is not None and run.status == "running"
        assert (run.conversation_id, run.user_id, run.root_call_id) == (
            state.cid,
            state.owner,
            lease.root_call_id,
        )
        assert run.root_call_id == f"agent_bg_follow_up_attempt_{job.claim_token.hex}_{job.claim_generation}"
        assert run.root_call_id != background_follow_up.background_follow_up_call_id(state.source_id)
        actual_runs.append((run.id, run.root_call_id))
        entered.set()
        await release.wait()

    state.on_call[1] = hold_generation
    assert await cold_poll(state) == 1
    await asyncio.wait_for(entered.wait(), timeout=30)
    change_active, snapshot_active, snapshot = await stream_state(state)
    assert change_active and snapshot_active
    assert snapshot["cursor"]["pending_collaboration"] is True

    release.set()
    await drain_background_tasks(timeout=30)
    change_active, snapshot_active, snapshot = await stream_state(state)
    assert (change_active, snapshot_active) == (False, False)
    assert snapshot["cursor"]["pending_collaboration"] is False
    assert len(actual_runs) == 1
    run_id, execution_root = actual_runs[0]
    run = await ConversationService.get_run(run_id)
    assert run is not None and run.status == "completed" and run.root_call_id == execution_root
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text("SELECT owner_id FROM conversation_root_turn_leases WHERE conversation_id=:id"),
                {"id": state.cid},
            )
            is None
        )
    with bound_scope_partition(state.partition):
        parts = await ConversationService.get_conversation_parts(state.cid, root_call_id=run.root_call_id)
    assert [(part.part_type, part.content) for part in parts if part.part_type == "agent_text"] == [
        ("agent_text", "Supported finding: 17.")
    ]


@pytest.mark.parametrize(
    ("table", "index"),
    [
        ("batch_jobs", "idx_batch_jobs_pending_root_wake"),
        ("persistence_outbox", "idx_persistence_outbox_pending_root_wake"),
    ],
)
async def test_pending_root_wake_query_uses_its_partial_index(completion_intent, table, index):
    """Fails if the liveness probe cannot use the index created for it."""
    state = completion_intent
    db = await get_database()
    assert db is not None
    async with get_async_session() as session, session.begin():
        await session.execute(sa.text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            row[0]
            for row in await session.execute(
                sa.text("EXPLAIN SELECT " + PENDING_ROOT_WAKE_SQL), {"conversation_id": state.cid}
            )
        )
    assert index in plan, plan
    assert f"Seq Scan on {table}" not in plan, plan
