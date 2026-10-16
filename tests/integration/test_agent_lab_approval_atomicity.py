from datetime import datetime
import os
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import StatementError

from framework.database.base import AGENT_LAB_ORIGIN_TYPE, SYSTEM_EVENT_PART_TYPE
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, Conversation, ConversationPart
from framework.database.postgresql import PostgreSQLDatabase

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.mark.asyncio
async def test_agent_lab_approval_rolls_back_and_retries_idempotently() -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    session_id = f"agent_lab_atomic_{suffix}"
    message_id = f"agent_lab_message_{suffix}"
    child_id = f"agent_lab_child_{suffix}"
    origin_id = f"agent_lab:recommendation:{session_id}:proposal-1"
    owner_user_id = "auth0|agent-lab-atomic-test"
    async with database.async_session_factory() as session:
        agent_id = await session.scalar(select(Agent.id))
    assert agent_id is not None
    expected_auto = {"mode": "auto", "proposals": [{"id": "proposal-1", "status": "recommended"}]}
    approved_auto = {"mode": "auto", "proposals": [{"id": "proposal-1", "status": "approved"}]}
    initial_metadata = {
        "agent_lab": {
            "auto": expected_auto,
            "candidates": [],
        },
        "unrelated_metadata": {"must_survive": True},
    }
    next_metadata = {
        "agent_lab": {
            "auto": approved_auto,
            "candidates": [
                {
                    "id": f"{agent_id}__agent_lab_slot_2",
                    "agent_id": agent_id,
                    "conversation_id": child_id,
                }
            ],
        },
        "unrelated_metadata": {"must_survive": True},
    }
    message_metadata = {
        "agent_lab_event": "message",
        "message_id": message_id,
        "responses": [{"candidate_id": f"{agent_id}__agent_lab_slot_2", "message_id": message_id}],
    }
    now = datetime.utcnow()

    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    Conversation(
                        id=session_id,
                        owner_user_id=owner_user_id,
                        title="Atomic approval test",
                        extra_metadata=initial_metadata,
                        origin_type=AGENT_LAB_ORIGIN_TYPE,
                        created_at=now,
                        updated_at=now,
                    ),
                    ConversationPart(
                        id=message_id,
                        conversation_id=session_id,
                        part_type=SYSTEM_EVENT_PART_TYPE,
                        seq=0,
                        content="Original response",
                        started_at=now,
                        extra_metadata={
                            "agent_lab_event": "message",
                            "message_id": message_id,
                            "unrelated_message_metadata": "must_survive",
                            "responses": [],
                        },
                    ),
                ]
            )
            await session.commit()

        with pytest.raises(StatementError):
            await database.commit_agent_lab_recommendation_approval(
                session_id=session_id,
                owner_user_id=owner_user_id,
                agent_id=agent_id,
                child_id=child_id,
                child_title="Atomic approval test - Agent 1",
                child_origin_id=origin_id,
                child_metadata={
                    "agent_lab": {
                        "experiment_id": session_id,
                        "candidate_id": f"{agent_id}__agent_lab_slot_2",
                    }
                },
                session_metadata=next_metadata,
                expected_agent_lab_metadata=initial_metadata["agent_lab"],
                message_id=message_id,
                message_responses=[object()],
            )

        async with database.async_session_factory() as session:
            assert await session.get(Conversation, child_id) is None
            parent = await session.get(Conversation, session_id)
            part = await session.get(ConversationPart, message_id)
            assert parent is not None
            assert parent.extra_metadata == initial_metadata
            assert part is not None
            assert part.content == "Original response"
            assert part.extra_metadata["unrelated_message_metadata"] == "must_survive"
            assert part.extra_metadata["responses"] == []

        committed = await database.commit_agent_lab_recommendation_approval(
            session_id=session_id,
            owner_user_id=owner_user_id,
            agent_id=agent_id,
            child_id=child_id,
            child_title="Atomic approval test - Agent 1",
            child_origin_id=origin_id,
            child_metadata={
                "agent_lab": {
                    "experiment_id": session_id,
                    "candidate_id": f"{agent_id}__agent_lab_slot_2",
                }
            },
            session_metadata=next_metadata,
            expected_agent_lab_metadata=initial_metadata["agent_lab"],
            message_id=message_id,
            message_responses=message_metadata["responses"],
        )
        assert committed is not None
        assert committed[0].metadata == next_metadata
        assert committed[1].id == child_id

        async with database.async_session_factory() as session:
            part = await session.get(ConversationPart, message_id)
            assert part is not None
            assert part.extra_metadata["unrelated_message_metadata"] == "must_survive"
            assert part.extra_metadata["responses"] == message_metadata["responses"]

        assert (
            await database.commit_agent_lab_recommendation_approval(
                session_id=session_id,
                owner_user_id=owner_user_id,
                agent_id=agent_id,
                child_id=child_id,
                child_title="Atomic approval test - Agent 1",
                child_origin_id=origin_id,
                child_metadata={
                    "agent_lab": {
                        "experiment_id": session_id,
                        "candidate_id": f"{agent_id}__agent_lab_slot_2",
                    }
                },
                session_metadata=next_metadata,
                expected_agent_lab_metadata=initial_metadata["agent_lab"],
                message_id=message_id,
                message_responses=message_metadata["responses"],
            )
            is None
        )

        async with database.async_session_factory() as session:
            children = (
                (
                    await session.execute(
                        select(Conversation).where(
                            Conversation.owner_user_id == owner_user_id,
                            Conversation.origin_id == origin_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert [child.id for child in children] == [child_id]
    finally:
        await database.delete_conversation(child_id)
        await database.delete_conversation(session_id)
        await database.close()
