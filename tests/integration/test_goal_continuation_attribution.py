from __future__ import annotations

from contextlib import asynccontextmanager
import os
from typing import AsyncIterator
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.schemas.goals import goal_overview_response
from framework.database.connection import parse_database_url
from framework.database.migration_models import Conversation
from framework.database.postgresql import PostgreSQLDatabase
from framework.goals.models import GoalContinuationCreate, GoalCreate
from framework.services import goal_service as goal_service_module
from framework.services.goal_service import GoalService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@asynccontextmanager
async def _goal_database(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[str]:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    conversation_id = f"goal_continuation_actor_{uuid4().hex}"

    async def _get_database() -> PostgreSQLDatabase:
        return database

    async def _notify_conversation_stream_changed(_conversation_id: str) -> None:
        return None

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(
        goal_service_module,
        "notify_conversation_stream_changed",
        _notify_conversation_stream_changed,
    )

    async with database.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                title="Goal continuation attribution integration test",
                extra_metadata={},
            )
        )
        await session.commit()

    try:
        yield conversation_id
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM conversations WHERE id = :conversation_id"),
                {"conversation_id": conversation_id},
            )
            await session.commit()
        await database.close()


async def test_continuation_close_actor_survives_persistence_and_overview_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _goal_database(monkeypatch) as conversation_id:
        user_id = f"auth0|{uuid4().hex}"
        snapshot = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective="Preserve the callback actor in the goal timeline",
                created_by_user_id=user_id,
                actor_type="user",
                actor_id=user_id,
            )
        )
        continuation = await GoalService.create_continuation(
            GoalContinuationCreate(
                goal_id=snapshot.goal.id,
                summary="Wait for the workflow callback",
                actor_type="agent",
                actor_id=f"call_{uuid4().hex}",
                workflow_id=f"journey_{uuid4().hex}",
                workflow_run_id=f"journey_run_{uuid4().hex}",
                wait_kind="wait_until",
                idempotency_key=f"wait_{uuid4().hex}",
            )
        )
        callback_actor_id = f"workflow_run_{uuid4().hex}"

        await GoalService.complete_continuation(
            continuation.id,
            actor_type="workflow",
            actor_id=callback_actor_id,
        )

        current = await GoalService.get_goal(snapshot.goal.id)
        assert current is not None
        events = await GoalService.list_recent_events(snapshot.goal.id, limit=20)
        response = goal_overview_response(
            reference_time=current.goal.updated_at,
            conversation_id=conversation_id,
            snapshot=current,
            timeline_total=events[-1].sequence,
            events=events,
            continuations=await GoalService.list_continuations(snapshot.goal.id, limit=20),
        )
        closed = next(event for event in response.timeline if event.event_type == "continuation_closed")

        assert closed.actor_type == "workflow"
        assert closed.actor_id == callback_actor_id
        assert closed.continuation_status == "completed"
