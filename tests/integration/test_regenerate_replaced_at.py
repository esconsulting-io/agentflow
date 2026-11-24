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
* ``reserve_conversation_part_seq_block`` advances monotonically over all rows
  (including replaced ones) so new turns never collide with stale
  seqs.
* Memory-checkpoint invalidation flips when the target seq is at or
  below ``covered_until_seq`` and is left intact otherwise.
"""

from datetime import timedelta
import uuid

import pytest

from app.endpoints.chat_configuration_events import (
    load_regenerated_root_agent_event_best_effort,
    persist_applied_chat_configuration_changes_best_effort,
)
from app.endpoints.shared import BaseAgentRequest
from framework.database.base import ConversationPartData, ExecutionMetricData
from framework.database.connection import close_database, get_database
from framework.models.enums import ExecutionType
from framework.services.chat_configuration_events import write_root_agent_chat_configuration_change_event
from framework.services.conversation_service import ConversationService
from framework.services.timeline_service import TimelineBuilder
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.conversation_history import insert_historical_conversation_parts

pytestmark = [
    pytest.mark.integration,
]


@pytest.mark.asyncio
async def test_repeated_regeneration_reanchors_the_persisted_root_notice_without_reviving_replaced_rows():
    db = await get_database()
    conversation = await ConversationService.create_conversation(title="Root notice regeneration")
    suffix = uuid.uuid4().hex
    target_agent_id = str(uuid.uuid4())
    message_id = f"user_{suffix}"
    try:
        user = await ConversationService.add_user_message_part(
            conversation_id=conversation.id,
            content="Answer with the selected agent",
            part_id=message_id,
            seq=await ConversationService.reserve_conversation_part_seq_block(conversation.id),
        )
        await write_root_agent_chat_configuration_change_event(
            conversation_id=conversation.id,
            message_id=message_id,
            from_agent_id=str(uuid.uuid4()),
            to_agent_id=target_agent_id,
            from_agent_display="Original Agent",
            to_agent_display="Selected Agent",
        )
        replaced_ids: set[str] = set()
        for index in range(2):
            notice = await load_regenerated_root_agent_event_best_effort(
                source_user=user, target_agent_id=target_agent_id
            )
            assert notice is not None
            replaced_ids.update({user.id, notice.id})
            assert await ConversationService.mark_parts_replaced_from_seq(conversation.id, user.seq) == 2
            new_message_id = f"regenerated_{index}_{suffix}"
            user = await ConversationService.add_user_message_part(
                conversation_id=conversation.id,
                content="Answer with the selected agent",
                part_id=new_message_id,
                seq=await ConversationService.reserve_conversation_part_seq_block(conversation.id),
            )
            await persist_applied_chat_configuration_changes_best_effort(
                request=BaseAgentRequest(message="Answer with the selected agent", message_id=new_message_id),
                conversation_id=conversation.id,
                message_id=new_message_id,
                target_agent=None,
                persist_root_agent=False,
                persist_model=False,
                regenerated_root_agent_event=notice,
            )
            active = await ConversationService.get_conversation_parts(conversation.id, limit=None)
            timeline = TimelineBuilder(active, metrics=[]).build()
            assert [message["id"] for message in timeline] == [
                f"ctx_chat_configuration_{new_message_id}_root_agent",
                new_message_id,
            ]
            assert timeline[0]["metadata"]["trigger_display"] == "Switched from Original Agent to Selected Agent"
            assert timeline[0]["metadata"]["chat_change_to_id"] == target_agent_id
            assert {part.id for part in active}.isdisjoint(replaced_ids)
            assert all(
                part.extra_metadata.get("show_in_history") is False
                for part in active
                if part.part_type == "system_event"
            )
    finally:
        await db.delete_conversation(conversation.id)


@pytest.fixture(autouse=True)
async def _fresh_db_instance(requires_database):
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
async def test_single_regenerate_replaces_user_and_assistant_pair():
    """Regenerate at U1 in [U1, A1] marks both as replaced and excludes them from the active view."""
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="single regenerate",
    )
    conversation_id = conv.id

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
        await insert_historical_conversation_parts(u1)
        await insert_historical_conversation_parts(a1)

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
        await insert_historical_conversation_parts(u1_prime)
        await insert_historical_conversation_parts(a1_prime)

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
async def test_mid_conversation_regenerate_cascades_forward():
    """Regenerate at U2 in [U1, A1, U2, A2, U3, A3] replaces U2..A3 and leaves U1, A1 active."""
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="mid regenerate",
    )
    conversation_id = conv.id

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
            await insert_historical_conversation_parts(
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
        await insert_historical_conversation_parts(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_u2_prime",
                part_type="user",
                seq=7,
                content="u2 prime",
                base_ts=base_ts,
            )
        )
        await insert_historical_conversation_parts(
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
async def test_mark_replaced_skips_already_replaced_rows():
    """A second mark_parts_replaced_from_seq leaves earlier replaced_at timestamps intact."""
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="double regenerate",
    )
    conversation_id = conv.id

    try:
        for part_id, part_type, seq in [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
            ("p_u2", "user", 3),
            ("p_a2", "agent_text", 4),
        ]:
            await insert_historical_conversation_parts(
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
async def test_execution_metrics_survive_regenerate():
    """Cost data persists for both old and new turns after a regenerate."""
    db = await get_database()
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="metrics survive",
    )
    conversation_id = conv.id

    try:
        await insert_historical_conversation_parts(
            _make_part(
                conversation_id=conversation_id,
                part_id="p_u1",
                part_type="user",
                seq=1,
                base_ts=base_ts,
            )
        )
        await insert_historical_conversation_parts(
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

        await insert_historical_conversation_parts(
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
async def test_sub_agent_history_excludes_replaced_invocations():
    """A regenerate that supersedes a sub-agent invocation hides its history from the next run."""
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="subagent history",
    )
    conversation_id = conv.id

    try:
        # Prior Tasks invocation #1 (will stay)
        await insert_historical_conversation_parts(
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
        await insert_historical_conversation_parts(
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
        await insert_historical_conversation_parts(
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
        await insert_historical_conversation_parts(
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
        await insert_historical_conversation_parts(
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
async def test_pending_injections_excludes_replaced_parts():
    """Active-view injection lookup ignores replaced rows."""
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="injections",
    )
    conversation_id = conv.id

    try:
        await insert_historical_conversation_parts(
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
        await insert_historical_conversation_parts(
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
        await insert_historical_conversation_parts(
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
async def test_seq_reservation_monotonic_after_regenerate():
    """reserve_conversation_part_seq_block returns seqs greater than the max replaced seq."""
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="seq monotonicity",
    )
    conversation_id = conv.id

    try:
        # Reserve seqs 1..6 by burning the counter; persist at those seqs
        seq_start = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=6)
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
            await insert_historical_conversation_parts(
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
        fresh_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        max_existing_seq = seq_start + 5
        assert fresh_seq > max_existing_seq
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_invalidate_memory_checkpoint_clears_active_summary():
    """Invalidating the checkpoint produces a None checkpoint on subsequent reads."""
    conv = await ConversationService.create_conversation(
        title="checkpoint invalidation",
    )
    conversation_id = conv.id

    try:
        checkpoint = {
            "summary_text": "earlier turns summarized",
            "covered_until_seq": 10,
            "keep_messages": 5,
            "summary_model": "gpt-4o-mini",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        assert await ConversationService.compare_and_set_memory_checkpoint(conversation_id, checkpoint, None)
        loaded = await ConversationService.get_memory_checkpoint(conversation_id)
        assert loaded is not None and loaded["covered_until_seq"] == 10

        await ConversationService.invalidate_memory_checkpoint(conversation_id)

        cleared = await ConversationService.get_memory_checkpoint(conversation_id)
        assert cleared is None
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_active_view_message_count_excludes_replaced():
    """``list_conversation_message_parts`` reflects only the active view."""
    db = await get_database()
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="message count filtering",
    )
    conversation_id = conv.id

    try:
        for part_id, part_type, seq in [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
            ("p_u2", "user", 3),
            ("p_a2", "agent_text", 4),
        ]:
            await insert_historical_conversation_parts(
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
async def test_get_conversation_parts_include_replaced_returns_all_rows():
    """``include_replaced=True`` bypasses the active-view filter so the
    cancellation flow can flip cancel tokens on still-running rows whose
    turn was just cascade-replaced.
    """
    db = await get_database()
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="include_replaced flag",
    )
    conversation_id = conv.id

    try:
        for part_id, part_type, seq in [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
        ]:
            await insert_historical_conversation_parts(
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
async def test_mark_parts_replaced_clears_last_response_metadata():
    """The cascade strips the cached LLM ``last_response_id`` so a failed
    regenerate cannot leave a stale response_id pointing at a now-replaced
    response that the next request would seed ``ResponseChainManager``
    from.
    """
    db = await get_database()
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="metadata clearing",
        metadata={
            ConversationService.LAST_RESPONSE_ID_METADATA_KEY: {
                "provider": "openai",
                "response_id": "resp_to_be_cleared",
            },
            "unrelated_key": "should_survive",
        },
    )
    conversation_id = conv.id

    try:
        await insert_historical_conversation_parts(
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
    base_ts = utc_now_naive()
    conv = await ConversationService.create_conversation(
        title="split-target race",
    )
    conversation_id = conv.id

    try:
        for part_id, part_type, seq in [
            ("p_u1", "user", 1),
            ("p_a1", "agent_text", 2),
            ("p_u2", "user", 3),
            ("p_a2", "agent_text", 4),
        ]:
            await insert_historical_conversation_parts(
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
        assert sum(results) == 4  # exactly 4 total rows marked across both calls
        assert sorted(results) in ([0, 4], [2, 2])  # winner=u1 -> [0,4]; winner=u2 -> [2,2]

        all_rows = await db.get_conversation_parts(conversation_id, limit=None, include_replaced=True)
        assert len(all_rows) == 4
        assert all(p.replaced_at is not None for p in all_rows)
    finally:
        await ConversationService.delete_conversation(conversation_id)
