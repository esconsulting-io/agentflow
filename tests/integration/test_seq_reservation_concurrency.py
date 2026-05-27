"""
Real DB concurrency tests for conversation sequence reservation.
"""

import asyncio
import os

import pytest

from framework.database.connection import close_database
from framework.services.conversation_service import ConversationService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    # Integration tests run with function-scoped event loops. Ensure cached
    # tenant DB instances are not reused across loops.
    await close_database()
    yield


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_reserve_conversation_part_seq_block_atomic_for_single_slot_parallel_calls():
    workers = 32

    conv = await ConversationService.create_conversation(
        title="Seq reservation atomic test",
    )
    conversation_id = conv.id

    try:
        starts = await asyncio.gather(
            *[
                ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
                for _ in range(workers)
            ]
        )

        assert len(starts) == workers
        assert len(set(starts)) == workers
        assert sorted(starts) == list(range(workers))

        next_start = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        assert next_start == workers
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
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
                ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=block_size)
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

        next_start = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        assert next_start == total_reserved
    finally:
        await ConversationService.delete_conversation(conversation_id)
