from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os

import pytest
from sqlalchemy import delete, event

from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.conversation_marker_store import ConversationMarkerStore
from agentflow_core.database.migration_models import Conversation, ConversationMarker
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def test_bulk_marker_read_preserves_visibility_state_order_limit_and_missing_conversations() -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    assert database.engine is not None

    suffix = RealTestDataFactory.create_unique_id("bulk_markers")
    conversation_a = f"conv_a_{suffix}"
    conversation_b = f"conv_b_{suffix}"
    missing_conversation = f"conv_missing_{suffix}"
    viewer_id = RealTestDataFactory.create_unique_id("viewer")
    other_user_id = RealTestDataFactory.create_unique_id("other_viewer")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    marker_query_count = 0

    def _count_marker_queries(_connection, _cursor, statement, _parameters, _context, _executemany) -> None:
        nonlocal marker_query_count
        if "FROM conversation_markers" in statement:
            marker_query_count += 1

    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    Conversation(
                        id=conversation_a,
                        origin_type="user_chat",
                        title="Bulk marker conversation A",
                        extra_metadata={},
                    ),
                    Conversation(
                        id=conversation_b,
                        origin_type="user_chat",
                        title="Bulk marker conversation B",
                        extra_metadata={},
                    ),
                    ConversationMarker(
                        id=f"cm_global_newest_{suffix}",
                        conversation_id=conversation_a,
                        user_id=None,
                        kind="needs_approval",
                        state="active",
                        source_type="approval_request",
                        source_id=RealTestDataFactory.create_unique_id("approval"),
                        value={"job_id": RealTestDataFactory.create_unique_id("job")},
                        created_at=now,
                        updated_at=now,
                    ),
                    ConversationMarker(
                        id=f"cm_viewer_older_{suffix}",
                        conversation_id=conversation_a,
                        user_id=viewer_id,
                        kind="needs_reply",
                        state="active",
                        source_type="question_request",
                        source_id=RealTestDataFactory.create_unique_id("question"),
                        value={"job_id": RealTestDataFactory.create_unique_id("job")},
                        created_at=now - timedelta(minutes=2),
                        updated_at=now - timedelta(minutes=2),
                    ),
                    ConversationMarker(
                        id=f"cm_other_user_{suffix}",
                        conversation_id=conversation_a,
                        user_id=other_user_id,
                        kind="needs_reply",
                        state="active",
                        source_type="question_request",
                        source_id=RealTestDataFactory.create_unique_id("question"),
                        value={"job_id": RealTestDataFactory.create_unique_id("job")},
                        created_at=now + timedelta(minutes=2),
                        updated_at=now + timedelta(minutes=2),
                    ),
                    ConversationMarker(
                        id=f"cm_resolved_{suffix}",
                        conversation_id=conversation_a,
                        user_id=viewer_id,
                        kind="needs_approval",
                        state="resolved",
                        source_type="approval_request",
                        source_id=RealTestDataFactory.create_unique_id("approval"),
                        value={"job_id": RealTestDataFactory.create_unique_id("job")},
                        created_at=now + timedelta(minutes=1),
                        updated_at=now + timedelta(minutes=1),
                        resolved_at=now + timedelta(minutes=1),
                    ),
                    ConversationMarker(
                        id=f"cm_conversation_b_{suffix}",
                        conversation_id=conversation_b,
                        user_id=viewer_id,
                        kind="needs_reply",
                        state="active",
                        source_type="question_request",
                        source_id=RealTestDataFactory.create_unique_id("question"),
                        value={"job_id": RealTestDataFactory.create_unique_id("job")},
                        created_at=now - timedelta(minutes=1),
                        updated_at=now - timedelta(minutes=1),
                    ),
                ]
            )
            await session.commit()

        event.listen(database.engine.sync_engine, "before_cursor_execute", _count_marker_queries)
        markers = await ConversationMarkerStore(database).list_conversation_markers_for_conversations(
            [conversation_b, missing_conversation, conversation_a],
            user_id=viewer_id,
            state="active",
            limit_per_conversation=2,
        )
        event.remove(database.engine.sync_engine, "before_cursor_execute", _count_marker_queries)

        assert marker_query_count == 1
        assert [marker.id for marker in markers] == [
            f"cm_global_newest_{suffix}",
            f"cm_viewer_older_{suffix}",
            f"cm_conversation_b_{suffix}",
        ]
        assert all(marker.conversation_id != missing_conversation for marker in markers)
        assert all(marker.user_id in {None, viewer_id} for marker in markers)
        assert all(marker.state == "active" for marker in markers)
    finally:
        if database.engine is not None and event.contains(
            database.engine.sync_engine,
            "before_cursor_execute",
            _count_marker_queries,
        ):
            event.remove(database.engine.sync_engine, "before_cursor_execute", _count_marker_queries)
        async with database.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id.in_([conversation_a, conversation_b])))
            await session.commit()
        await database.close()
