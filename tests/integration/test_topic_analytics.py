"""Counts and Explorer drill-through agree, including multi-label and UTC boundaries."""

from datetime import date

import pytest
from sqlalchemy import text

from framework.conversation_topics.analytics import analytics
from framework.database.connection import get_async_session, get_database

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_topic_analytics_matches_explorer_without_double_counting():
    async with get_async_session() as session:
        await session.execute(
            text("""INSERT INTO conversation_topics(id,name,description,source,active,color)
            VALUES ('analytics-a','A','First topic','admin',true,'#4285F4'),
                   ('analytics-b','B','Archived topic','admin',false,'#8E24AA')""")
        )
        await session.execute(
            text("""INSERT INTO conversations(id,created_at,is_active,origin_type)
            VALUES ('a','2026-01-05',true,'user_chat'), ('b','2026-01-11 23:59:59',true,'user_chat'),
                   ('c','2026-01-19',true,'user_chat'), ('end','2026-01-26',true,'user_chat'),
                   ('lab','2026-01-06',true,'agent_lab'), ('deleted','2026-01-06',false,'user_chat')""")
        )
        await session.execute(
            text("""INSERT INTO conversation_topic_assignments(conversation_id,topic_id)
            VALUES ('a','analytics-a'),('a','analytics-b'),('b','analytics-a'),('end','analytics-a'),
                   ('lab','analytics-a'),('deleted','analytics-a')""")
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
    chats = await db.list_conversations(**filters)
    assert {c.id for c in chats} == {"a", "b"}
    assert await db.count_conversations(**filters) == 2


async def test_feedback_counts_visible_rated_responses_and_explorer_matches():
    """Count each rated response, exclude hidden responses, and preserve conversation drill-through."""
    async with get_async_session() as session:
        await session.execute(
            text("""
            INSERT INTO conversation_topics(id,name,description,source,active,color)
            VALUES ('feedback-topic','Feedback','Test','admin',true,'#4285F4');
        """)
        )
        for cid in ("positive", "negative", "mixed", "unrated"):
            await session.execute(
                text("""
                INSERT INTO conversations(id,created_at,is_active,origin_type)
                VALUES (:id,'2026-01-05',true,'user_chat')
            """),
                {"id": cid},
            )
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
            INSERT INTO conversation_parts(id,conversation_id,part_type,seq,content,feedback,parent_call_id)
            VALUES ('hidden-negative','positive','agent_text',2,'Delegated answer','thumbs_down','child')
        """)
        )
        await session.commit()
    result = await analytics(date(2026, 1, 5), date(2026, 1, 12))
    topic = next(t for t in result.topics if t.id == "feedback-topic")
    assert topic.counts == [4]
    assert topic.feedback.model_dump(mode="json") == {"positive": 3, "negative": 2}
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
        assert {c.id for c in await db.list_conversations(**filters)} == expected
        assert await db.count_conversations(**filters) == len(expected)
