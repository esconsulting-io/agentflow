"""Real PostgreSQL ownership grants survive coalesced rollover and child adoption."""

import asyncio
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from agentflow_core.execution.root_turn import hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.models.executable import (
    ExecutionContext,
    adopt_owned_seq_block,
    ensure_owned_seq_capacity,
    reserve_owned_seq_block,
)
from tests.integration import test_root_turn_ownership as ownership

conversation = ownership.conversation
pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_durable_rollovers_coalesce_and_exclude_an_interleaved_child_range(
    conversation, processing_tenant, monkeypatch
):
    monkeypatch.setattr(conversation_part_store, "DEFAULT_SEQ_BLOCK_SIZE", 128)
    reserve = conversation_part_store.reserve_conversation_part_seq_block
    grants = []

    async def observe_grant(conversation_id, block_size=None, *, session=None):
        start = await reserve(conversation_id, block_size, session=session)
        grants.append((start, start + block_size))
        return start

    monkeypatch.setattr(conversation_part_store, "reserve_conversation_part_seq_block", observe_grant)
    root = f"rollover_{uuid4().hex}"
    run = await ConversationService.create_run(
        conversation_id=conversation.id, root_call_id=root, user_id=ownership.OWNER
    )
    async with hold_root_turn(tenant_id=processing_tenant, conversation_id=conversation.id, run_id=run.id) as lease:
        with bind_root_turn(lease):
            start, end = await reserve_owned_seq_block(conversation.id)
            context = ExecutionContext(
                call_id=root, conversation_id=conversation.id, initial_seq=start, seq_block_end=end
            )
            issued = []
            while context.seq_counter < end - 1:
                issued.append(context.next_seq())
            await asyncio.gather(*(ensure_owned_seq_capacity(context) for _ in range(5)))
            assert len(grants) == 2
            issued.append(context.next_seq())
            child_start = await adopt_owned_seq_block(context, child_block_size=128)
            child_end = child_start + 128
            assert context.seq_counter == child_end
            parent_end = context.seq_block_end
            while context.seq_counter < parent_end - 1:
                issued.append(context.next_seq())
            await asyncio.gather(*(ensure_owned_seq_capacity(context) for _ in range(5)))
            assert len(grants) == 4
            issued.append(context.next_seq())
            async with get_async_session() as session:
                durable_end = await session.scalar(
                    sa.text("SELECT next_conversation_part_seq FROM conversations WHERE id=:id"),
                    {"id": conversation.id},
                )
            assert durable_end == context.seq_block_end == grants[-1][1]
            assert issued == sorted(set(issued))
            assert not any(child_start <= seq < child_end for seq in issued)
            assert all(any(lower <= seq < upper for lower, upper in grants) for seq in issued)
            await ConversationService.finalize_run(run.id, status="completed")


async def test_root_model_stream_crosses_durable_ranges_without_replay_or_child_overlap(monkeypatch, prepared_catalog):
    from agentflow_core.agents.agent import Agent
    from tests.integration.tools.background_children import background_children

    pieces = [f"rollover-{index:03d} " for index in range(320)]

    def script(_call):
        return pieces

    async with background_children(monkeypatch, prepared_catalog) as start:
        harness = await start(script)
        monkeypatch.setattr(conversation_part_store, "DEFAULT_SEQ_BLOCK_SIZE", 128)
        reserve = conversation_part_store.reserve_conversation_part_seq_block
        grants = []
        foreign_range = None

        async def observe_grant(conversation_id, block_size=None, *, session=None):
            nonlocal foreign_range
            size = conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE if block_size is None else block_size
            if len(grants) == 1 and foreign_range is None:
                foreign_start = await reserve(conversation_id, size, session=session)
                foreign_range = (foreign_start, foreign_start + size)
            lower = await reserve(conversation_id, size, session=session)
            grants.append((lower, lower + size))
            return lower

        monkeypatch.setattr(conversation_part_store, "reserve_conversation_part_seq_block", observe_grant)
        run_agent = Agent.run
        emitted = []

        async def observe_run(agent, *args, **kwargs):
            async for event in run_agent(agent, *args, **kwargs):
                emitted.append(event)
                yield event

        monkeypatch.setattr(Agent, "run", observe_run)
        await harness.root_turn("Emit the numbered rollover pieces.")
        parts = await harness.parts()
        assert len(harness.provider.calls) == 1
        texts = [part.content for part in parts if part.part_type == "agent_text" and part.parent_call_id is None]
        assert "".join(texts) == "".join(pieces)
        assert 4 <= len(grants) <= 2 + (len(pieces) + 128) // 64
        assert foreign_range is not None
        lower, upper = foreign_range
        all_seqs = [part.seq for part in parts]
        all_seqs.extend(event.seq for event in emitted if event.seq is not None)
        assert all(any(start <= seq < end for start, end in grants) for seq in all_seqs)
        assert not any(lower <= seq < upper for seq in all_seqs)
        assert len(parts) == len({part.seq for part in parts})
