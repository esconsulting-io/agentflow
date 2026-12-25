from __future__ import annotations

from contextlib import asynccontextmanager
import os
from typing import AsyncIterator

import pytest
from sqlalchemy import text

from agentflow_core.database.base import CONVERSATION_OWNER_GRANT_SOURCE
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Conversation, ConversationGrant
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.goal_runs import goal_service as goal_service_module
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalCheckpoint, GoalCreate
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database]


@asynccontextmanager
async def _goal_database(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[PostgreSQLSessionPool, str, str]]:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    conversation_id = RealTestDataFactory.create_unique_id("goal_summary")
    user_id = f"auth0|{RealTestDataFactory.create_unique_id('goal_summary_user')}"

    async def _get_database() -> PostgreSQLSessionPool:
        return database

    async def _no_op(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _no_op)
    monkeypatch.setattr(goal_service_module, "enqueue_goal_progress_follow_up", _no_op)
    monkeypatch.setattr(goal_service_module, "mark_cancelled", _no_op)
    monkeypatch.setattr(goal_service_module, "cancel_goal_external_wait_best_effort", _no_op)

    async with database.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                owner_user_id=user_id,
                title="Goal summary integration test",
                extra_metadata={},
            )
        )
        session.add(
            ConversationGrant(
                id=RealTestDataFactory.create_unique_id("cgrant"),
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id=user_id,
                access_level="owner",
                grant_source=CONVERSATION_OWNER_GRANT_SOURCE,
                granted_by_user_id=user_id,
            )
        )
        await session.commit()

    try:
        yield database, conversation_id, user_id
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM conversations WHERE id = :conversation_id"),
                {"conversation_id": conversation_id},
            )
            await session.commit()
        await database.close()


async def _conversation_metadata(database: PostgreSQLSessionPool, conversation_id: str) -> dict[str, object]:
    async with database.async_session_factory() as session:
        return (
            await session.execute(
                text("SELECT extra_metadata FROM conversations WHERE id = :conversation_id"),
                {"conversation_id": conversation_id},
            )
        ).scalar_one()


async def test_paused_goal_stays_open_until_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _goal_database(monkeypatch) as (database, conversation_id, user_id):
        created = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective="Keep the conversation goal summary honest",
                created_by_user_id=user_id,
                actor_type="user",
                actor_id=user_id,
            )
        )
        await GoalService.pause_conversation_goal(conversation_id, user_id=user_id)

        metadata = await _conversation_metadata(database, conversation_id)
        assert metadata["active_goal_id"] == created.goal.id
        assert metadata["active_goal_status"] == "paused"
        assert "last_goal_id" not in metadata

        resumed = await GoalService.resume_conversation_goal(conversation_id, user_id=user_id)
        await GoalService.record_checkpoint(
            created.goal.id,
            GoalCheckpoint(
                expected_version=resumed.goal.version,
                outcome="cancel",
                actor_type="user",
                actor_id=user_id,
                status_message="Cancelled by user.",
            ),
        )

        metadata = await _conversation_metadata(database, conversation_id)
        assert "active_goal_id" not in metadata
        assert metadata["last_goal_id"] == created.goal.id
        assert metadata["last_goal_status"] == "cancelled"
