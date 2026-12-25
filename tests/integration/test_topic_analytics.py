"""Counts and Explorer drill-through agree, including multi-label and UTC boundaries."""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, text

from agentflow_core.conversation_topics.analytics import analytics
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_read_store import ConversationReadStore
from agentflow_core.database.migration_models import Conversation, ConversationTopic

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_topic_analytics_matches_explorer_without_double_counting():
    async with get_async_session() as session:
        await session.execute(
            text("""INSERT INTO conversation_topics(id,name,description,source,active,color)
            VALUES ('analytics-a','A','First topic','admin',true,'#4285F4'),
                   ('analytics-b','B','Archived topic','admin',false,'#8E24AA')""")
        )
        await session.execute(
            text("""INSERT INTO conversations(id,created_at,archived_at,origin_type)
            VALUES ('a','2026-01-05',NULL,'user_chat'), ('b','2026-01-11 23:59:59',NULL,'user_chat'),
                   ('c','2026-01-19',NULL,'user_chat'), ('end','2026-01-26',NULL,'user_chat'),
                   ('lab','2026-01-06',NULL,'agent_lab'), ('deleted','2026-01-06','2026-01-07','user_chat')""")
        )
        await session.execute(
            text("""INSERT INTO conversation_topic_assignments(conversation_id,topic_id)
            VALUES ('a','analytics-a'),('a','analytics-b'),('b','analytics-a'),('end','analytics-a'),
                   ('lab','analytics-a'),('deleted','analytics-a')""")
        )
        await session.execute(
            text("UPDATE conversations SET owner_user_id='analytics-owner' WHERE owner_user_id IS NULL")
        )
        await session.commit()
    async with get_async_session() as session:
        await session.execute(
            text("""
            INSERT INTO conversations(id,created_at,origin_type,owner_user_id,scope_partition_key)
            VALUES ('experiment','2026-01-06','experiment','analytics-owner',NULL),
                   ('direct','2026-01-06','direct_tool_chat','analytics-owner',NULL),
                   ('ownerless','2026-01-06','user_chat',NULL,NULL),
                   ('partitioned','2026-01-06','user_chat','analytics-owner','automation:test')
        """)
        )
        await session.commit()
    result = await analytics(date(2026, 1, 5), date(2026, 1, 26))
    assert result.weeks == [date(2026, 1, 5), date(2026, 1, 12), date(2026, 1, 19)]
    assert result.conversations == [2, 0, 1]
    assert result.classified == [2, 0, 0]
    assert [(t.id, t.counts, t.active) for t in result.topics] == [
        ("analytics-a", [2, 0, 0], True),
        ("analytics-b", [1, 0, 0], False),
    ]
    db = await get_database()
    filters = {
        "created_from": date(2026, 1, 5),
        "created_before": date(2026, 1, 12),
        "topic_id": "analytics-a",
        "exclude_origin_type": "agent_lab,system_chat",
    }
    chats = await ConversationReadStore(db).list_conversations(**filters)
    assert {c.id for c in chats} == {"a", "b"}
    assert await ConversationReadStore(db).count_conversations(**filters) == 2


async def test_feedback_counts_visible_rated_responses_and_explorer_matches():
    """Count each rated response, exclude hidden responses, and preserve conversation drill-through."""
    async with get_async_session() as session:
        await session.execute(
            text("""
            INSERT INTO conversation_topics(id,name,description,source,active,color)
            VALUES ('feedback-topic','Feedback','Test','admin',true,'#4285F4'),
                   ('feedback-second','Second topic','Test','admin',true,'#8E24AA');
        """)
        )
        for cid in ("positive", "negative", "mixed", "unrated", "unclassified"):
            await session.execute(
                text("""
                INSERT INTO conversations(id,created_at,origin_type)
                VALUES (:id,'2026-01-05','user_chat')
            """),
                {"id": cid},
            )
            if cid == "unclassified":
                continue
            await session.execute(
                text("""
                INSERT INTO conversation_topic_assignments(conversation_id,topic_id)
                VALUES (:id,'feedback-topic')
            """),
                {"id": cid},
            )
        for cid, votes in (
            ("positive", ["thumbs_up", "thumbs_up"]),
            ("negative", ["thumbs_down"]),
            ("mixed", ["thumbs_up", "thumbs_down"]),
            ("unrated", [None]),
            ("unclassified", ["thumbs_up", "thumbs_down", "thumbs_up"]),
        ):
            for seq, vote in enumerate(votes):
                await session.execute(
                    text("""
                    INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content,feedback)
                    VALUES (:id,:cid,'agent_text',:seq,'Answer',:vote)
                """),
                    {"id": f"{cid}-{seq}", "cid": cid, "seq": seq, "vote": vote},
                )
        await session.execute(
            text("""
            INSERT INTO conversation_topic_assignments(conversation_id,topic_id)
            VALUES ('positive','feedback-second')
        """)
        )
        await session.execute(
            text("""
            INSERT INTO conversations(id,created_at,origin_type,owner_user_id)
            VALUES ('outside','2026-01-12','user_chat','analytics-owner')
        """)
        )
        await session.execute(
            text("""
            INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content,feedback)
            VALUES ('outside-rated','outside','agent_text',0,'Later answer','thumbs_down')
        """)
        )
        await session.execute(
            text("""
            INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content,feedback,parent_call_id)
            VALUES ('hidden-negative','positive','agent_text',2,'Delegated answer','thumbs_down','child')
        """)
        )
        await session.execute(
            text("UPDATE conversations SET owner_user_id='analytics-owner' WHERE owner_user_id IS NULL")
        )
        await session.commit()
    result = await analytics(date(2026, 1, 5), date(2026, 1, 12))
    topic = next(t for t in result.topics if t.id == "feedback-topic")
    assert topic.counts == [4]
    assert topic.feedback.model_dump(mode="json") == {"positive": 3, "negative": 2}
    assert result.conversations == [5]
    assert result.classified == [4]
    assert result.unclassified_feedback.model_dump() == {"positive": 2, "negative": 1}
    assert result.feedback_quality.model_dump() == {"responses": 9, "positive": 5, "negative": 3}
    db = await get_database()
    for feedback, expected in {
        "positive": {"positive", "mixed"},
        "negative": {"negative", "mixed"},
        "none": {"unrated"},
    }.items():
        filters = {
            "topic_id": "feedback-topic",
            "feedback": feedback,
            "created_from": date(2026, 1, 5),
            "created_before": date(2026, 1, 12),
            "exclude_origin_type": "agent_lab,system_chat",
        }
        assert {c.id for c in await ConversationReadStore(db).list_conversations(**filters)} == expected
        assert await ConversationReadStore(db).count_conversations(**filters) == len(expected)


@pytest.mark.parametrize("count", [1, 50])
async def test_analytics_aggregates_totals_and_topics_in_one_lease_without_counting_unclassified_feedback(count):
    db = await get_database()
    prefix = uuid4().hex
    topic_id = prefix + "-topic"
    ids = [prefix + str(index) for index in range(count)]
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO conversation_topics(id,name,description,source,active,color) "
                "VALUES(:id,'Budget fixture','Fixture','admin',true,'#4285F4')"
            ),
            {"id": topic_id},
        )
        await session.execute(
            text("INSERT INTO conversations(id,created_at,origin_type) VALUES(:id,'2050-01-03','user_chat')"),
            [{"id": ident} for ident in ids],
        )
        await session.execute(
            text("INSERT INTO conversation_topic_assignments(conversation_id,topic_id) VALUES(:id,:topic)"),
            {"id": ids[0], "topic": topic_id},
        )
        await session.execute(
            text(
                "INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content,feedback) "
                "VALUES(:part,:id,'agent_text',0,'Fixture',:feedback)"
            ),
            [
                {"part": ident + "-part", "id": ident, "feedback": "thumbs_up" if i == 0 else "thumbs_down"}
                for i, ident in enumerate(ids)
            ],
        )
        await session.execute(
            text("UPDATE conversations SET owner_user_id='analytics-owner' WHERE owner_user_id IS NULL")
        )
        await session.commit()
    counts = {"sql": 0, "checkouts": 0}

    def query(*args):
        counts["sql"] += 1

    def checkout(*args):
        counts["checkouts"] += 1

    event.listen(db.engine.sync_engine, "after_cursor_execute", query)
    event.listen(db.engine.sync_engine, "checkout", checkout)
    try:
        actual = await analytics(date(2050, 1, 3), date(2050, 1, 10))
        assert actual.conversations == [count]
        assert actual.classified == [1]
        assert [(topic.id, topic.counts, topic.feedback.model_dump()) for topic in actual.topics] == [
            (topic_id, [1], {"positive": 1, "negative": 0})
        ]
        assert counts == {"sql": 2, "checkouts": 1}  # Aggregate SELECT plus the retained local timeout.
    finally:
        event.remove(db.engine.sync_engine, "after_cursor_execute", query)
        event.remove(db.engine.sync_engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id.in_(ids)))
            await session.execute(delete(ConversationTopic).where(ConversationTopic.id == topic_id))
            await session.execute(
                text("UPDATE conversations SET owner_user_id='analytics-owner' WHERE owner_user_id IS NULL")
            )
            await session.commit()
