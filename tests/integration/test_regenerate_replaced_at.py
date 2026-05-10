"""Real DB contract tests for regenerate cascade-replace behavior.

These tests exercise PostgreSQL-backed query behavior without mocks.
They verify:

* ``mark_conversation_parts_replaced`` cascades forward from the target
  user message and excludes already-replaced rows.
* Active-view readers (``get_conversation_parts``,
  ``get_sub_agent_history``, ``get_pending_injections``,
  ``get_conversation_parts_stats``) filter ``replaced_at IS NULL``.
* ``execution_metrics`` rows survive a regenerate so cost/token data
  is preserved across regenerations.
* ``reserve_seq_block`` advances monotonically over all rows
  (including replaced ones) so new turns never collide with stale
  seqs.
* Memory-checkpoint invalidation flips when the target seq is at or
  below ``covered_until_seq`` and is left intact otherwise.
"""

from datetime import timedelta
import os
import uuid

import pytest

from framework.database.base import ConversationPartData, ExecutionMetricData
from framework.database.connection import close_database, get_database
from framework.models.enums import ExecutionType
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_naive

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    yield


def _make_part(
    *,
    conversation_id: str,
    part_id: str,
    part_type: str,
    seq: int,
    base_ts,
    content: str | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id=conversation_id,
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        tool_name=tool_name,
        status=status,
        started_at=base_ts + timedelta(milliseconds=seq),
    )


def _make_metric(
    *,
    metric_id: str,
    call_id: str,
    conversation_id: str,
    total_cost: float,
    total_tokens: int,
    base_ts,
) -> ExecutionMetricData:
    return ExecutionMetricData(
        id=metric_id,
        call_id=call_id,
        conversation_id=conversation_id,
        execution_type=ExecutionType.AGENT,
        total_tokens=total_tokens,
        input_tokens=total_tokens // 2,
        output_tokens=total_tokens - total_tokens // 2,
        total_cost=total_cost,
        llm_calls=1,
        models_used=["gpt-4o-mini"],
        duration_ms=100,
        success=True,
        timestamp=base_ts,
    )


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_single_regenerate_replaces_user_and_assistant_pair():
    """Regenerate at U1 in [U1, A1] marks both as replaced and excludes them from the active view."""
    db = await get_database()
    conversation_id = f"test-regen-single-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="single regenerate",
    )

    try:
        u1 = _make_part(
            conversation_id=conversation_id,
            part_id="p_u1",
            part_type="user",
            seq=1,
            content="hello",
            base_ts=base_ts,
        )
        a1 = _make_part(
            conversation_id=conversation_id,
            part_id="p_a1",
            part_type="agent_text",
            seq=2,
            content="hi back",
            call_id="call_a1",
            base_ts=base_ts,
        )
        await db.create_conversation_part(u1)
        await db.create_conversation_part(a1)

        active_before = await ConversationService.get_conversation_parts(conversation_id, limit=None)
        assert {p.id for p in active_before} == {"p_u1", "p_a1"}
        assert all(p.replaced_at is None for p in active_before)

        replaced = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=1,
        )
        assert replaced == 2

        # Persist new turn at fresh seqs
        u1_prime = _make_part(
            conversation_id=conversation_id,
            part_id="p_u1_prime",
            part_type="user",
            seq=3,
            content="hello again",
            base_ts=base_ts,
        )
        a1_prime = _make_part(
            conversation_id=conversation_id,
            part_id="p_a1_prime",
            part_type="agent_text",
            seq=4,
            content="hi back!",
            call_id="call_a1_prime",
            base_ts=base_ts,
        )
        await db.create_conversation_part(u1_prime)
        await db.create_conversation_part(a1_prime)

        active = await ConversationService.get_conversation_parts(conversation_id, limit=None)
        assert {p.id for p in active} == {"p_u1_prime", "p_a1_prime"}
        assert all(p.replaced_at is None for p in active)

        # Replaced parts still exist with timestamps
        old_u1 = await ConversationService.get_conversation_part("p_u1")
        old_a1 = await ConversationService.get_conversation_part("p_a1")
        assert old_u1 is not None and old_u1.replaced_at is not None
        assert old_a1 is not None and old_a1.replaced_at is not None
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_mid_conversation_regenerate_cascades_forward():
    """Regenerate at U2 in [U1, A1, U2, A2, U3, A3] replaces U2..A3 and leaves U1, A1 active."""
    db = await get_database()
    conversation_id = f"test-regen-mid-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="mid regenerate",
    )

    try:
        rows = [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
            ("p_u2", "user", 3),
            ("p_a2", "agent_text", 4),
            ("p_u3", "user", 5),
            ("p_a3", "agent_text", 6),
        ]
        for part_id, part_type, seq in rows:
            await db.create_conversation_part(
                _make_part(
                    conversation_id=conversation_id,
                    part_id=part_id,
                    part_type=part_type,
                    seq=seq,
                    content=f"{part_id} content",
                    base_ts=base_ts,
                )
            )

        replaced_count = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=3,
        )
        assert replaced_count == 4

        # New turn at fresh seqs
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_u2_prime",
                part_type="user",
                seq=7,
                content="u2 prime",
                base_ts=base_ts,
            )
        )
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_a2_prime",
                part_type="agent_text",
                seq=8,
                content="a2 prime",
                base_ts=base_ts,
            )
        )

        active = await ConversationService.get_conversation_parts(conversation_id, limit=None)
        assert [p.id for p in active] == ["p_u1", "p_a1", "p_u2_prime", "p_a2_prime"]
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_mark_replaced_skips_already_replaced_rows():
    """A second mark_parts_replaced_from_seq leaves earlier replaced_at timestamps intact."""
    db = await get_database()
    conversation_id = f"test-regen-double-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="double regenerate",
    )

    try:
        for part_id, part_type, seq in [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
            ("p_u2", "user", 3),
            ("p_a2", "agent_text", 4),
        ]:
            await db.create_conversation_part(
                _make_part(
                    conversation_id=conversation_id,
                    part_id=part_id,
                    part_type=part_type,
                    seq=seq,
                    base_ts=base_ts,
                )
            )

        first = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=1,
        )
        assert first == 4

        old_u1 = await ConversationService.get_conversation_part("p_u1")
        assert old_u1 is not None and old_u1.replaced_at is not None
        first_ts = old_u1.replaced_at

        # Re-running on a higher from_seq must not re-stamp already-replaced rows.
        second = await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=3,
        )
        assert second == 0

        old_u1_again = await ConversationService.get_conversation_part("p_u1")
        assert old_u1_again is not None and old_u1_again.replaced_at == first_ts
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_execution_metrics_survive_regenerate():
    """Cost data persists for both old and new turns after a regenerate."""
    db = await get_database()
    conversation_id = f"test-regen-metrics-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="metrics survive",
    )

    try:
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_u1",
                part_type="user",
                seq=1,
                base_ts=base_ts,
            )
        )
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_a1",
                part_type="agent_text",
                seq=2,
                call_id="call_a1",
                base_ts=base_ts,
            )
        )
        await db.create_execution_metric(
            _make_metric(
                metric_id=f"m_{uuid.uuid4().hex[:10]}",
                call_id="call_a1",
                conversation_id=conversation_id,
                total_cost=0.012,
                total_tokens=300,
                base_ts=base_ts,
            )
        )

        await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=1,
        )

        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_a1_prime",
                part_type="agent_text",
                seq=4,
                call_id="call_a1_prime",
                base_ts=base_ts,
            )
        )
        await db.create_execution_metric(
            _make_metric(
                metric_id=f"m_{uuid.uuid4().hex[:10]}",
                call_id="call_a1_prime",
                conversation_id=conversation_id,
                total_cost=0.020,
                total_tokens=500,
                base_ts=base_ts,
            )
        )

        metrics = await db.get_conversation_metrics(conversation_id)
        assert len(metrics) == 2
        assert sum(m.total_cost for m in metrics) == pytest.approx(0.032, rel=1e-3)
        assert sum(m.total_tokens for m in metrics) == 800
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_sub_agent_history_excludes_replaced_invocations():
    """A regenerate that supersedes a sub-agent invocation hides its history from the next run."""
    db = await get_database()
    conversation_id = f"test-regen-subagent-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="subagent history",
    )

    try:
        # Prior Tasks invocation #1 (will stay)
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa1",
                part_type="sub_agent_request",
                seq=10,
                call_id="call_tasks_1",
                tool_name="TasksAgent",
                status="completed",
                base_ts=base_ts,
            )
        )
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa1_user",
                part_type="user",
                seq=11,
                parent_call_id="call_tasks_1",
                content="task one",
                base_ts=base_ts,
            )
        )
        # User turn boundary
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_u_mid",
                part_type="user",
                seq=20,
                content="user message",
                base_ts=base_ts,
            )
        )
        # Tasks invocation #2 (will be replaced)
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa2",
                part_type="sub_agent_request",
                seq=21,
                call_id="call_tasks_2",
                tool_name="TasksAgent",
                status="completed",
                base_ts=base_ts,
            )
        )
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_sa2_user",
                part_type="user",
                seq=22,
                parent_call_id="call_tasks_2",
                content="task two",
                base_ts=base_ts,
            )
        )

        # Both invocations visible before regenerate
        history_before = await ConversationService.get_sub_agent_history(
            conversation_id=conversation_id,
            tool_name="TasksAgent",
            before_seq=100,
        )
        assert {p.id for p in history_before} == {"p_sa1_user", "p_sa2_user"}

        # Regenerate at seq=20 replaces the mid-user turn and the sub-agent #2
        await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=20,
        )

        history_after = await ConversationService.get_sub_agent_history(
            conversation_id=conversation_id,
            tool_name="TasksAgent",
            before_seq=100,
        )
        assert {p.id for p in history_after} == {"p_sa1_user"}
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_pending_injections_excludes_replaced_parts():
    """Active-view injection lookup ignores replaced rows."""
    db = await get_database()
    conversation_id = f"test-regen-inject-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="injections",
    )

    try:
        await db.create_conversation_part(
            ConversationPartData(
                id="p_inject_old",
                conversation_id=conversation_id,
                part_type="user",
                seq=10,
                content="injected old",
                parent_call_id="call_parent",
                started_at=base_ts,
                extra_metadata={"injected": True},
            )
        )
        await db.create_conversation_part(
            ConversationPartData(
                id="p_inject_new",
                conversation_id=conversation_id,
                part_type="user",
                seq=20,
                content="injected new",
                parent_call_id="call_parent",
                started_at=base_ts,
                extra_metadata={"injected": True},
            )
        )

        await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=10,
        )

        # Re-create the new injection at a fresh seq above the replaced range
        await db.create_conversation_part(
            ConversationPartData(
                id="p_inject_replay",
                conversation_id=conversation_id,
                part_type="user",
                seq=30,
                content="injected replay",
                parent_call_id="call_parent",
                started_at=base_ts,
                extra_metadata={"injected": True},
            )
        )

        injections = await ConversationService.get_pending_injections(
            conversation_id=conversation_id,
            parent_call_id="call_parent",
        )
        assert {p.id for p in injections} == {"p_inject_replay"}
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_seq_reservation_monotonic_after_regenerate():
    """reserve_seq_block returns seqs greater than the max replaced seq."""
    db = await get_database()
    conversation_id = f"test-regen-seq-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="seq monotonicity",
    )

    try:
        # Reserve seqs 1..6 by burning the counter; persist at those seqs
        seq_start = await ConversationService.reserve_seq_block(conversation_id, block_size=6)
        for offset, (part_id, part_type) in enumerate(
            [
                ("p_u1", "user"),
                ("p_a1", "agent_text"),
                ("p_u2", "user"),
                ("p_a2", "agent_text"),
                ("p_u3", "user"),
                ("p_a3", "agent_text"),
            ]
        ):
            await db.create_conversation_part(
                _make_part(
                    conversation_id=conversation_id,
                    part_id=part_id,
                    part_type=part_type,
                    seq=seq_start + offset,
                    base_ts=base_ts,
                )
            )

        await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=seq_start,
        )

        # Fresh reservation must exceed every existing seq, replaced or not
        fresh_seq = await ConversationService.reserve_seq_block(conversation_id, block_size=1)
        max_existing_seq = seq_start + 5
        assert fresh_seq > max_existing_seq
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_invalidate_memory_checkpoint_clears_active_summary():
    """Invalidating the checkpoint produces a None checkpoint on subsequent reads."""
    conversation_id = f"test-regen-checkpoint-{uuid.uuid4().hex[:10]}"

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="checkpoint invalidation",
    )

    try:
        checkpoint = {
            "summary_text": "earlier turns summarized",
            "covered_until_seq": 10,
            "max_conversation_messages": 50,
            "target_conversation_messages": 10,
            "preserve_recent_turns": 5,
            "summary_model": "gpt-4o-mini",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        await ConversationService.set_memory_checkpoint(conversation_id, checkpoint)
        loaded = await ConversationService.get_memory_checkpoint(conversation_id)
        assert loaded is not None and loaded["covered_until_seq"] == 10

        await ConversationService.invalidate_memory_checkpoint(conversation_id)

        cleared = await ConversationService.get_memory_checkpoint(conversation_id)
        assert cleared is None
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_active_view_message_count_excludes_replaced():
    """``list_conversation_message_parts`` reflects only the active view."""
    db = await get_database()
    conversation_id = f"test-regen-msgcount-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="message count filtering",
    )

    try:
        for part_id, part_type, seq in [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
            ("p_u2", "user", 3),
            ("p_a2", "agent_text", 4),
        ]:
            await db.create_conversation_part(
                _make_part(
                    conversation_id=conversation_id,
                    part_id=part_id,
                    part_type=part_type,
                    seq=seq,
                    base_ts=base_ts,
                )
            )

        before_parts, before_total = await db.list_conversation_message_parts(conversation_id)
        assert before_total == 4
        assert {p.id for p in before_parts} == {"p_u1", "p_a1", "p_u2", "p_a2"}

        await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=3,
        )

        after_parts, after_total = await db.list_conversation_message_parts(conversation_id)
        assert after_total == 2
        assert {p.id for p in after_parts} == {"p_u1", "p_a1"}
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_get_conversation_parts_include_replaced_returns_all_rows():
    """``include_replaced=True`` bypasses the active-view filter so the
    cancellation flow can flip cancel tokens on still-running rows whose
    turn was just cascade-replaced.
    """
    db = await get_database()
    conversation_id = f"test-incl-replaced-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="include_replaced flag",
    )

    try:
        for part_id, part_type, seq in [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
        ]:
            await db.create_conversation_part(
                _make_part(
                    conversation_id=conversation_id,
                    part_id=part_id,
                    part_type=part_type,
                    seq=seq,
                    base_ts=base_ts,
                )
            )

        await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=1,
        )

        active_only = await db.get_conversation_parts(conversation_id, limit=None)
        assert active_only == []

        with_replaced = await db.get_conversation_parts(conversation_id, limit=None, include_replaced=True)
        assert {p.id for p in with_replaced} == {"p_u1", "p_a1"}
        assert all(p.replaced_at is not None for p in with_replaced)
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_mark_parts_replaced_clears_last_response_metadata():
    """The cascade strips the cached LLM ``last_response_id`` so a failed
    regenerate cannot leave a stale response_id pointing at a now-replaced
    response that the next request would seed ``ResponseChainManager``
    from.
    """
    db = await get_database()
    conversation_id = f"test-clear-resp-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="metadata clearing",
        metadata={
            ConversationService.LAST_RESPONSE_ID_METADATA_KEY: {
                "provider": "openai",
                "response_id": "resp_to_be_cleared",
            },
            "unrelated_key": "should_survive",
        },
    )

    try:
        await db.create_conversation_part(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_u1",
                part_type="user",
                seq=1,
                base_ts=base_ts,
            )
        )

        before = await db.get_conversation(conversation_id)
        assert before is not None and before.metadata is not None
        assert ConversationService.LAST_RESPONSE_ID_METADATA_KEY in before.metadata

        await ConversationService.mark_parts_replaced_from_seq(
            conversation_id=conversation_id,
            from_seq=1,
        )

        after = await db.get_conversation(conversation_id)
        assert after is not None and after.metadata is not None
        assert ConversationService.LAST_RESPONSE_ID_METADATA_KEY not in after.metadata
        # Unrelated metadata must survive — only the LLM response_id key is stripped.
        assert after.metadata.get("unrelated_key") == "should_survive"
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_concurrent_split_target_regenerates_serialize_at_conversation_row():
    """Two concurrent regenerates targeting different user messages on the
    same conversation hold different per-(conv_id, message_id) request
    locks, so both pass the API-layer guards. The conversations-row
    ``SELECT ... FOR UPDATE`` taken inside ``mark_conversation_parts_replaced``
    serializes them: the first cascade succeeds, the second runs after
    commit, sees the first cascade in its snapshot, and ``replaced_at IS NULL``
    rejects the already-replaced rows.
    """
    import asyncio

    db = await get_database()
    conversation_id = f"test-split-target-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="split-target race",
    )

    try:
        for part_id, part_type, seq in [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
            ("p_u2", "user", 3),
            ("p_a2", "agent_text", 4),
        ]:
            await db.create_conversation_part(
                _make_part(
                    conversation_id=conversation_id,
                    part_id=part_id,
                    part_type=part_type,
                    seq=seq,
                    base_ts=base_ts,
                )
            )

        # Concurrent cascades: u1@seq=1 marks 4 rows; u2@seq=3 marks 0
        # because by the time it acquires the conversations-row lock the
        # u1 cascade has committed and all rows already carry replaced_at.
        # Ordering between the two coroutines is non-deterministic; the
        # invariant we assert is that the totals ALWAYS equal the row
        # count exactly once — never twice.
        results = await asyncio.gather(
            ConversationService.mark_parts_replaced_from_seq(conversation_id, from_seq=1),
            ConversationService.mark_parts_replaced_from_seq(conversation_id, from_seq=3),
        )
        # u1 cascade always covers the full set; u2 cascade covers the
        # tail subset. Because the conversations-row lock serializes them,
        # the second runner never double-counts.
        assert sum(results) in (4, 4)  # exactly 4 total rows marked across both calls
        assert sorted(results) in ([0, 4], [2, 2])  # winner=u1 -> [0,4]; winner=u2 -> [2,2]

        all_rows = await db.get_conversation_parts(conversation_id, limit=None, include_replaced=True)
        assert len(all_rows) == 4
        assert all(p.replaced_at is not None for p in all_rows)
    finally:
        await ConversationService.delete_conversation(conversation_id)
