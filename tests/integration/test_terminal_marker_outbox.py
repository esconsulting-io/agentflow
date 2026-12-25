"""Fallback terminal markers replay after the producer and root lease are gone."""

import time

import pytest
import sqlalchemy as sa

from agentflow_core.agents.response_write_fences import bind_response_root
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.job_control.root_turn_authority import RootTurnLease
from agentflow_core.database.response_write_fences import revoke_response_writers_in_session
from agentflow_core.execution.executable import Executable
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.root_turn_leases import acquire_root_turn, release_root_turn
from agentflow_core.execution_contract import ExecutionType, RootTurnAuthorityLost
from agentflow_core.models.executable import ExecutionContext, reserve_owned_seq_block
from agentflow_core.outbox_service import drain_outbox, enqueue_outbox
from tests.integration import test_root_turn_ownership as ownership

conversation = ownership.conversation
pytestmark = [pytest.mark.integration, pytest.mark.database]


class MarkerAgent(Executable):
    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, input, context):
        if False:
            yield


@pytest.mark.parametrize(
    "status,tamper,revoked",
    [("cancelled", False, False), ("failed", False, False), ("cancelled", True, False), ("cancelled", False, True)],
)
async def test_terminal_marker_replays_after_terminal_producer_and_release(
    conversation, processing_tenant, monkeypatch, status, tamper, revoked
):
    run_id = await ownership._start_run(conversation, "terminal-marker")
    run = await ConversationService.get_run(run_id)
    grant = await acquire_root_turn(conversation.id, "terminal-marker", run_id=run_id)
    lease = RootTurnLease(grant.authority, time.monotonic() + 60, run_id=run_id, root_call_id=run.root_call_id)
    start, end = await reserve_owned_seq_block(conversation.id)
    context = ExecutionContext(
        call_id=run.root_call_id,
        root_call_id=run.root_call_id,
        conversation_id=conversation.id,
        conversation_history=[],
        initial_seq=start,
        seq_block_end=end,
    )
    # Kill the fast-apply wake, preserving the actual protected durable intent.
    monkeypatch.setattr("agentflow_core.outbox_service.schedule_outbox_apply", lambda *_args: None)
    agent = MarkerAgent(name="marker-agent")
    metadata = {"cancelled": True, "terminal_outcome": "user_stopped"} if status == "cancelled" else {"is_error": True}
    content = "" if status == "cancelled" else "**Error**: Agent run failed."
    try:
        with bind_root_turn(lease), bind_response_root(run.root_call_id):
            await agent._persist_terminal_marker(context, content=content, status=status, metadata=metadata)
            async with get_async_session() as session:
                row = (
                    (
                        await session.execute(
                            sa.text("SELECT id,payload FROM persistence_outbox WHERE handler='record_text_segment'")
                        )
                    )
                    .mappings()
                    .one()
                )
                payload = row["payload"]["intent"]
                part_id = payload["part_id"]
            assert await ConversationService.get_conversation_part(part_id) is None
            if tamper:
                async with get_async_session() as session:
                    await session.execute(
                        sa.text("""UPDATE persistence_outbox
                        SET payload=jsonb_set(payload,'{intent,content}','"unwanted text"'::jsonb) WHERE id=:id"""),
                        {"id": row["id"]},
                    )
                    await session.commit()
            if revoked:
                async with get_async_session() as session:
                    await revoke_response_writers_in_session(session, conversation.id, root_call_ids=[run.root_call_id])
                    await session.commit()
                with pytest.raises(RootTurnAuthorityLost):
                    await enqueue_outbox(
                        "record_text_segment",
                        {
                            "conversation_id": conversation.id,
                            "call_id": run.root_call_id,
                            "root_call_id": run.root_call_id,
                            "part_id": "seg_unwanted",
                            "content": "ordinary output",
                            "seq": context.next_seq(),
                        },
                    )
            await ConversationService.finalize_run(run_id, status=status)
    finally:
        await release_root_turn(grant.authority)
    await drain_outbox(limit=1)
    if tamper or revoked:
        assert await ConversationService.get_conversation_part(part_id) is None
        async with get_async_session() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT next_retry_at='infinity'::timestamptz FROM persistence_outbox WHERE id=:id"),
                    {"id": row["id"]},
                )
                is True
            )
        return
    part = await ConversationService.get_conversation_part(part_id)
    assert part is not None
    assert part.status == status and part.content == content
    assert part.extra_metadata.items() >= metadata.items()
    async with get_async_session() as session:
        assert (
            await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox WHERE id=:id"), {"id": row["id"]})
            == 0
        )
        assert (
            await session.scalar(sa.text("SELECT count(*) FROM conversation_parts WHERE id=:id"), {"id": part_id}) == 1
        )
