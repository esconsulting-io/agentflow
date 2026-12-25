from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from agentflow_core.database import conversation_part_queries
from agentflow_core.database.base import SYSTEM_EVENT_PART_TYPE
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Conversation, ConversationPart
from agentflow_core.database.postgresql import PostgreSQLSessionPool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def test_postgresql_system_event_parts_upsert_insert_update_and_reject_invalid_existing_parts() -> None:
    database_url = os.environ["DATABASE_URL"]
    database = PostgreSQLSessionPool(parse_database_url(database_url))
    await database.initialize()

    suffix = uuid4().hex
    conversation_id = f"test_sys_evt_{suffix}"
    other_conversation_id = f"test_sys_evt_other_{suffix}"
    part_id = f"ctx_action_{suffix}"
    wrong_conversation_part_id = f"ctx_wrong_conv_{suffix}"
    wrong_type_part_id = f"ctx_wrong_type_{suffix}"
    expected_system_event_seq = 11
    expected_next_conversation_part_seq = 12

    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    Conversation(
                        id=conversation_id, origin_type="user_chat", title="System event upsert test", extra_metadata={}
                    ),
                    Conversation(
                        id=other_conversation_id,
                        origin_type="user_chat",
                        title="Other system event upsert test",
                        extra_metadata={},
                    ),
                    ConversationPart(
                        id=wrong_conversation_part_id,
                        conversation_id=other_conversation_id,
                        part_type=SYSTEM_EVENT_PART_TYPE,
                        seq=0,
                        content="<system_events>other</system_events>",
                        display_metadata={},
                        extra_metadata={},
                    ),
                    ConversationPart(
                        id=wrong_type_part_id,
                        conversation_id=conversation_id,
                        part_type="user",
                        seq=10,
                        content="not a system event",
                        display_metadata={},
                        extra_metadata={},
                    ),
                ]
            )
            await session.commit()

        async with database.async_session_factory() as session:
            await conversation_part_queries.upsert_system_event_parts(
                session,
                conversation_id=conversation_id,
                system_events=[
                    {
                        "part_id": part_id,
                        "content": "<system_events>created</system_events>",
                        "extra_metadata": {"artifact_id": "art_1", "action": "create"},
                    }
                ],
            )
            await session.commit()

        async with database.async_session_factory() as session:
            part = await session.get(ConversationPart, part_id)
            conversation = await session.get(Conversation, conversation_id)

            assert part is not None
            assert part.conversation_id == conversation_id
            assert part.part_type == SYSTEM_EVENT_PART_TYPE
            assert part.seq == expected_system_event_seq
            assert part.content == "<system_events>created</system_events>"
            assert part.extra_metadata == {"artifact_id": "art_1", "action": "create"}
            assert conversation is not None
            assert conversation.next_conversation_part_seq == expected_next_conversation_part_seq
            assert conversation.replay_version == 1

        async with database.async_session_factory() as session:
            await conversation_part_queries.upsert_system_event_parts(
                session,
                conversation_id=conversation_id,
                system_events=[
                    {
                        "part_id": part_id,
                        "content": "<system_events>updated</system_events>",
                        "extra_metadata": {"artifact_id": "art_1", "action": "update"},
                    }
                ],
            )
            await session.commit()

        async with database.async_session_factory() as session:
            parts = (
                (
                    await session.execute(
                        select(ConversationPart).where(ConversationPart.conversation_id == conversation_id)
                    )
                )
                .scalars()
                .all()
            )
            part = await session.get(ConversationPart, part_id)
            conversation = await session.get(Conversation, conversation_id)

            assert [stored_part.id for stored_part in parts if stored_part.id == part_id] == [part_id]
            assert part is not None
            assert part.seq == expected_system_event_seq
            assert part.content == "<system_events>updated</system_events>"
            assert part.extra_metadata == {"artifact_id": "art_1", "action": "update"}
            assert conversation is not None
            assert conversation.next_conversation_part_seq == expected_next_conversation_part_seq
            assert conversation.replay_version == 2
            updated_completed_at = part.completed_at

        async with database.async_session_factory() as session:
            await conversation_part_queries.upsert_system_event_parts(
                session,
                conversation_id=conversation_id,
                system_events=[
                    {
                        "part_id": part_id,
                        "content": "<system_events>updated</system_events>",
                        "extra_metadata": {"artifact_id": "art_1", "action": "update"},
                    }
                ],
            )
            await session.commit()

        async with database.async_session_factory() as session:
            part = await session.get(ConversationPart, part_id)
            conversation = await session.get(Conversation, conversation_id)

            assert part is not None
            assert part.completed_at == updated_completed_at
            assert conversation is not None
            assert conversation.next_conversation_part_seq == expected_next_conversation_part_seq
            assert conversation.replay_version == 2

        async with database.async_session_factory() as session:
            with pytest.raises(ValueError, match="belongs to conversation"):
                await conversation_part_queries.upsert_system_event_parts(
                    session,
                    conversation_id=conversation_id,
                    system_events=[
                        {
                            "part_id": wrong_conversation_part_id,
                            "content": "<system_events>wrong conversation</system_events>",
                            "extra_metadata": {},
                        }
                    ],
                )

        async with database.async_session_factory() as session:
            with pytest.raises(ValueError, match="is not a system_event part"):
                await conversation_part_queries.upsert_system_event_parts(
                    session,
                    conversation_id=conversation_id,
                    system_events=[
                        {
                            "part_id": wrong_type_part_id,
                            "content": "<system_events>wrong type</system_events>",
                            "extra_metadata": {},
                        }
                    ],
                )
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM conversations WHERE id IN (:conversation_id, :other_conversation_id)"),
                {
                    "conversation_id": conversation_id,
                    "other_conversation_id": other_conversation_id,
                },
            )
            await session.commit()
        await database.close()
