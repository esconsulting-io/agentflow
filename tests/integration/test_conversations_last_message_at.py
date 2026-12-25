"""Real-PG roundtrip for the visible-part ``last_message_at`` clamp.

The unit suite asserts the ``GREATEST(COALESCE(col, 'epoch'::timestamp), :now)``
shape via the captured ``text()`` statement, but a typo in the embedded
SQL (``GREATTEST``, missing cast, etc.) would still pass the string match —
SQLAlchemy's ``text(...)`` is opaque to the dialect. This test exercises
the real INSERT path against PostgreSQL so the query plan executes and any
malformed SQL raises ``ProgrammingError`` at the driver layer.

It also locks the runtime semantics:

* A visible-part insert (user message / top-level agent_text) bumps
  ``last_message_at`` to a fresh value.
* A non-visible-part insert (tool_request, system_event) bumps
  ``updated_at`` but leaves ``last_message_at`` exactly where the prior
  visible insert left it.
* A second visible-part insert advances ``last_message_at`` further —
  the GREATEST clamp does not freeze the column to the first write.
"""

from datetime import timedelta

import pytest

from agentflow_core.agents.response_write_fences import standalone_conversation_writer
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.utils.datetime_utils import utc_now_aware

pytestmark = [
    pytest.mark.usefixtures("requires_database", "fresh_database_instance"),
    pytest.mark.integration,
]


async def test_visible_part_insert_bumps_last_message_at_and_clamp_is_monotonic(owned_agent_runtime):
    """End-to-end: visible inserts advance ``last_message_at``; non-visible
    inserts leave it alone; the GREATEST clamp keeps the column monotonic
    across multiple visible writes.
    """
    db = await get_database()
    base_ts = utc_now_aware()
    conv = await ConversationService.create_conversation(
        title="last_message_at clamp", owner_user_id=get_user_id(), agent_id=get_agent_id()
    )
    conversation_id = conv.id

    try:
        # 1. User message (visible) — first write to ``last_message_at``.
        await ConversationPartStore(db).create_conversation_part(
            ConversationPartData(
                id="p_user_1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="hi",
                started_at=base_ts,
            )
        )
        after_user = await ConversationService.get_conversation(conversation_id)
        assert after_user is not None
        assert after_user.last_message_at is not None, "Visible insert must populate last_message_at"
        last_after_user = after_user.last_message_at

        async with standalone_conversation_writer(
            conversation_id=conversation_id,
            call_id="call_a1",
            parent_call_id=None,
            user_id=get_user_id(),
            message_id="p_user_1",
            agent_id=get_agent_id(),
        ) as run:
            # 2. Tool request (NOT visible) — must not change ``last_message_at``.
            await ConversationPartStore(db).create_conversation_part(
                ConversationPartData(
                    id="p_tool_req",
                    conversation_id=conversation_id,
                    part_type="tool_request",
                    seq=2,
                    content="call X",
                    started_at=base_ts + timedelta(seconds=1),
                )
            )
            after_tool = await ConversationService.get_conversation(conversation_id)
            assert after_tool is not None
            assert after_tool.last_message_at == last_after_user, (
                "Non-visible insert must leave last_message_at frozen on the prior visible bump"
            )
            # ``updated_at`` still advances on the non-visible insert.
            assert after_tool.updated_at >= after_user.updated_at

            # 3. Agent-text reply (visible) — must advance ``last_message_at`` past the prior value.
            await ConversationPartStore(db).create_conversation_part(
                ConversationPartData(
                    id="p_agent_1",
                    conversation_id=conversation_id,
                    part_type="agent_text",
                    seq=3,
                    content="hello",
                    call_id="call_a1",
                    started_at=base_ts + timedelta(seconds=2),
                )
            )
            after_agent = await ConversationService.get_conversation(conversation_id)
            assert after_agent is not None
            assert after_agent.last_message_at is not None
            assert after_agent.last_message_at > last_after_user, (
                "Second visible insert must advance last_message_at — GREATEST keeps "
                "the latest of (current_column, :now), so a newer :now wins."
            )
            assert run is not None
            assert await settle_conversation_run(run_id=run.id, status="completed") is None
    finally:
        await ConversationService.delete_conversation(conversation_id)
