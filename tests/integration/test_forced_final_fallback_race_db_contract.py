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
and committed, writer-bound outbox replay through its real handler, reproducing the
race ordering: fallback persist first (row absent → UPDATE misses), then the
lagging pre-tool inline-apply. Exactly ONE ``agent_text`` row must survive.
"""

import pytest
from sqlalchemy import text

from agentflow_core.agents._models import ChatTurnResult
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.agents.turn_response import _segment_part_id
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.execution_contract import HANDLER_RECORD_AGENT_TEXT_SEGMENT
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.outbox_service import _apply_with_claim, enqueue_outbox
from agentflow_core.workers.outbox_handlers import register_default_outbox_handlers

pytestmark = [pytest.mark.usefixtures("requires_database", "fresh_database_instance"), pytest.mark.integration]


async def test_sub_agent_forced_final_fallback_outbox_not_yet_applied_writes_one_row(owned_agent_runtime, monkeypatch):
    answer = "Pulled the account list; three deals are at risk."

    register_default_outbox_handlers()
    db = await get_database()
    conv = await ConversationService.create_conversation(
        title="forced-final fallback race", owner_user_id=get_user_id(), agent_id=get_agent_id()
    )
    conversation_id = conv.id

    # Capture what the fallback enqueues so we can replay the lagging inline-apply
    # by hand AFTER the fallback persist — reproducing the race ordering.
    enqueued: list[dict] = []

    async def _capture_enqueue(handler, payload, **_kwargs):  # noqa: ANN001, ARG001
        # Defer application only: the real enqueue still captures authority and commits the intent.
        outbox_id = await enqueue_outbox(handler, payload, apply_inline=False)
        enqueued.append({"id": outbox_id, "handler": handler, "payload": payload})
        return outbox_id

    monkeypatch.setattr("agentflow_core.agents.turn_response.enqueue_outbox", _capture_enqueue)

    try:
        async with standalone_conversation_writer(
            conversation_id=conversation_id,
            call_id="root_call_race",
            parent_call_id=None,
            user_id=get_user_id(),
            message_id=None,
            agent_id=get_agent_id(),
        ) as run:
            assert run is not None
            with bind_response_root("root_call_race"):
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

                pre_tool_payload = {
                    "conversation_id": conversation_id,
                    "call_id": context.call_id,
                    "parent_call_id": context.call_id,
                    "root_call_id": context.root_call_id,
                    "content": answer,
                    "seq": content_start_seq,
                    "part_id": outbox_part_id,
                }
                pre_tool_id = await enqueue_outbox(
                    HANDLER_RECORD_AGENT_TEXT_SEGMENT, pre_tool_payload, apply_inline=False
                )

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

                # Apply the fallback's committed intent first, then the lagging pre-tool
                # intent through the real stored-row authority/handler/delete transaction.
                await _apply_with_claim(enqueued[0]["id"], enqueued[0]["handler"], enqueued[0]["payload"])
                await _apply_with_claim(pre_tool_id, HANDLER_RECORD_AGENT_TEXT_SEGMENT, pre_tool_payload)
                async with db.async_session_factory() as session:
                    assert (
                        await session.scalar(
                            text(
                                "SELECT COUNT(*) FROM persistence_outbox "
                                "WHERE id IN (CAST(:fallback AS uuid), CAST(:pre_tool AS uuid))"
                            ),
                            {"fallback": enqueued[0]["id"], "pre_tool": pre_tool_id},
                        )
                        == 0
                    )

                agent_text_rows = await ConversationPartReadStore(db).get_conversation_parts(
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
                assert await settle_conversation_run(run_id=run.id, status="completed", error_info=None) is None

    finally:
        await ConversationService.delete_conversation(conversation_id)
