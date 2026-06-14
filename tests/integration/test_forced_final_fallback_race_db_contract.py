"""Real DB contract test for the sub-agent forced-final fallback race.

Finding #1 (audit/agent-misc-fixes): a sub-agent's pre-tool text is persisted
via the OUTBOX under a deterministic ``outbox_text`` part id. ``enqueue_outbox``
commits the outbox row synchronously, but the actual ``conversation_parts``
write is a fire-and-forget inline-apply that can lag. If a max_turns run's
forced wrap-up stays empty and falls back to that pre-tool answer BEFORE the
inline-apply has landed, ``_complete_or_record_turn_text`` issues an UPDATE on
the not-yet-existent row. The UPDATE matches nothing and the code must NOT then
write a fresh ``seg_<uuid>`` row — that would duplicate the answer once the
lagging inline-apply finally lands under the original part id.

This exercises the real ``_complete_or_record_turn_text`` against PostgreSQL
and the real ``_record_agent_text_segment`` outbox handler, reproducing the
race ordering: fallback persist first (row absent → UPDATE misses), then the
lagging pre-tool inline-apply. Exactly ONE ``agent_text`` row must survive.
"""

import os

import pytest

from framework.agents._models import ChatTurnResult
from framework.agents.agent import _segment_part_id
from framework.agents.sub_agent import SubAgent
from framework.database.connection import close_database, get_database
from framework.models.executable import ExecutionContext
from framework.services.conversation_service import ConversationService
from framework.services.outbox_handlers import (
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    register_default_outbox_handlers,
)
from framework.services.outbox_service import get_registered_handlers

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.sub_agents,
]


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    yield


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_sub_agent_forced_final_fallback_outbox_not_yet_applied_writes_one_row(monkeypatch):
    answer = "Pulled the account list; three deals are at risk."

    register_default_outbox_handlers()
    record_segment_handler = get_registered_handlers()[HANDLER_RECORD_AGENT_TEXT_SEGMENT]
    db = await get_database()
    conv = await ConversationService.create_conversation(title="forced-final fallback race")
    conversation_id = conv.id

    # Capture what the fallback enqueues so we can replay the lagging inline-apply
    # by hand AFTER the fallback persist — reproducing the race ordering.
    enqueued: list[dict] = []

    async def _capture_enqueue(handler, payload, **_kwargs):  # noqa: ANN001, ARG001
        enqueued.append({"handler": handler, "payload": payload})

    monkeypatch.setattr("framework.agents.agent.enqueue_outbox", _capture_enqueue)

    try:
        sub_agent = SubAgent(name="ChildAgent", llm_service=object(), max_turns=1)
        context = ExecutionContext(
            call_id="child_call_race",
            parent_call_id="parent_call_race",
            root_call_id="root_call_race",
            conversation_id=conversation_id,
            conversation_history=[],
        )

        content_start_seq = context.next_seq()
        # The deterministic part id the pre-tool outbox write uses AND the
        # forced-final fallback reuses as its idempotency key.
        outbox_part_id = _segment_part_id(context, "outbox_text", content_start_seq)

        # Forced-final fallback path: the durable streaming row does not exist
        # yet (sub-agent + lagging inline-apply), so the UPDATE inside
        # ``_complete_or_record_turn_text`` misses. ``durable_text_part_id`` is
        # the pre-tool outbox part id (``last_assistant_part_id``).
        await sub_agent._complete_or_record_turn_text(
            context=context,
            parent_call_id=context.call_id,
            turn_result=ChatTurnResult(
                content=answer,
                tool_calls=[],
                reasoning="",
                content_start_seq=context.next_seq(),
                reasoning_start_seq=None,
                durable_text_part_id=outbox_part_id,
            ),
            phase="final_no_tools",
            extra_metadata={"final_response": True},
        )

        # The fix must route the UPDATE-miss through the idempotent outbox under
        # the SAME part id, not a fresh ``seg_<uuid>`` row.
        assert len(enqueued) == 1, f"fallback must enqueue exactly one outbox write, got {enqueued!r}"
        assert enqueued[0]["handler"] == HANDLER_RECORD_AGENT_TEXT_SEGMENT
        assert enqueued[0]["payload"]["part_id"] == outbox_part_id, (
            "the UPDATE-miss fallback must reuse the pre-tool outbox part id so a "
            "lagging inline-apply collides and is absorbed; "
            f"got {enqueued[0]['payload']['part_id']!r}"
        )

        # Apply the fallback's enqueued write (the row now lands once).
        await record_segment_handler(enqueued[0]["payload"])

        # Now the lagging pre-tool inline-apply finally lands — same part id,
        # same content. The handler must absorb the PK collision, NOT duplicate.
        await record_segment_handler(
            {
                "conversation_id": conversation_id,
                "call_id": context.call_id,
                "parent_call_id": context.call_id,
                "root_call_id": context.root_call_id,
                "content": answer,
                "seq": content_start_seq,
                "part_id": outbox_part_id,
            }
        )

        agent_text_rows = await db.get_conversation_parts(
            conversation_id,
            part_type="agent_text",
            include_replaced=True,
        )
        answer_rows = [p for p in agent_text_rows if p.content == answer]
        assert len(answer_rows) == 1, (
            f"forced-final fallback race produced {len(answer_rows)} agent_text rows for the "
            f"answer; expected exactly one (the outbox part id absorbs the lagging inline-apply). "
            f"Rows: {[(p.id, p.seq) for p in answer_rows]!r}"
        )
        assert answer_rows[0].id == outbox_part_id
    finally:
        await ConversationService.delete_conversation(conversation_id)
