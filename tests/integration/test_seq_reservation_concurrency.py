"""
Real DB concurrency tests for conversation sequence reservation.
"""

import asyncio

import pytest

from agentflow_core import conversation_part_store
from agentflow_core.conversation_management.conversation_service import ConversationService

pytestmark = [
    pytest.mark.usefixtures("requires_database", "fresh_database_instance"),
    pytest.mark.integration,
]


async def test_reserve_conversation_part_seq_block_atomic_for_single_slot_parallel_calls():
    workers = 32

    conv = await ConversationService.create_conversation(
        title="Seq reservation atomic test",
    )
    conversation_id = conv.id

    try:
        starts = await asyncio.gather(
            *[
                conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=1)
                for _ in range(workers)
            ]
        )

        assert len(starts) == workers
        assert len(set(starts)) == workers
        assert sorted(starts) == list(range(workers))

        next_start = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        assert next_start == workers
    finally:
        await ConversationService.delete_conversation(conversation_id)


async def test_reserve_conversation_part_seq_block_non_overlapping_ranges_under_parallel_load():
    workers = 16
    block_size = 8
    total_reserved = workers * block_size

    conv = await ConversationService.create_conversation(
        title="Seq reservation range test",
    )
    conversation_id = conv.id

    try:
        starts = await asyncio.gather(
            *[
                conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=block_size)
                for _ in range(workers)
            ]
        )

        assert len(starts) == workers
        assert len(set(starts)) == workers

        reserved_slots: list[int] = []
        for start in starts:
            reserved_slots.extend(range(start, start + block_size))

        assert len(reserved_slots) == total_reserved
        assert len(set(reserved_slots)) == total_reserved
        assert min(reserved_slots) == 0
        assert max(reserved_slots) == total_reserved - 1

        next_start = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        assert next_start == total_reserved
    finally:
        await ConversationService.delete_conversation(conversation_id)
