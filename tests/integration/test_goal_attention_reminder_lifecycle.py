from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
from typing import AsyncIterator
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentflow_core.conversation_management import conversation_service as conversation_service_module
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database import clock as database_clock
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Conversation
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.goal_runs import goal_service as goal_service_module
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.conversation_markers import goal_attention_marker_id
from agentflow_core.goals.errors import GoalAttentionEpisodeConflictError
from agentflow_core.goals.models import GoalCheckpoint, GoalContinuationCreate, GoalCreate, GoalSnapshot
from agentflow_core.utils.datetime_utils import utc_now_naive
from agentflow_core.workers import goal_continuation_reconciliation as reconciliation

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]

REMINDER_AFTER_SECONDS = 2 * 24 * 60 * 60


@asynccontextmanager
async def _goal_database(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[PostgreSQLSessionPool, str]]:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    conversation_id = f"goal_attention_reminder_{uuid4().hex}"

    async def _get_database() -> PostgreSQLSessionPool:
        return database

    async def _notify_conversation_stream_changed(_conversation_id: str) -> None:
        return None

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(conversation_service_module, "get_database", _get_database)
    monkeypatch.setattr(reconciliation, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify_conversation_stream_changed)
    monkeypatch.setattr(
        "agentflow_core.database.conversation_marker_store.notify_conversation_stream_changed",
        _notify_conversation_stream_changed,
    )

    async with database.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                title="Goal attention reminder integration test",
                extra_metadata={"ticket_11_test": True},
            )
        )
        await session.commit()

    try:
        yield database, conversation_id
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM conversations WHERE id = :conversation_id"),
                {"conversation_id": conversation_id},
            )
            await session.commit()
        await database.close()


async def test_attention_episode_reminders_dismissal_and_reentry_persist_one_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)}

    async def controlled_database_clock(_session=None):
        return clock["now"].replace(tzinfo=None)

    async def controlled_aware_database_clock(_session=None):
        return clock["now"]

    monkeypatch.setattr(database_clock, "now_naive", controlled_database_clock)
    monkeypatch.setattr(database_clock, "utc_now", controlled_aware_database_clock)
    monkeypatch.setattr("agentflow_core.database.conversation_part_queries.utc_now_aware", lambda: clock["now"])

    async with _goal_database(monkeypatch) as (database, conversation_id):
        creator_id = f"auth0|{uuid4().hex}"
        created = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective="Send the reviewed draft",
                created_by_user_id=creator_id,
                actor_type="user",
                actor_id=creator_id,
            )
        )
        waiting = await GoalService.record_checkpoint(
            created.goal.id,
            GoalCheckpoint(
                expected_version=created.goal.version,
                outcome="ask_user",
                actor_type="agent",
                status_message="Review the draft.",
                attention_marker_kind="needs_review",
                metadata={"waiting_on_artifact": {"artifact_id": "artifact_1"}},
            ),
        )
        marker_id = goal_attention_marker_id(created.goal.id)
        episode_started_at = clock["now"] - timedelta(days=3)
        async with database.async_session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE conversation_markers
                    SET created_at = :episode_started_at,
                        updated_at = :episode_started_at
                    WHERE id = :marker_id
                    """
                ),
                {"episode_started_at": episode_started_at, "marker_id": marker_id},
            )
            await session.commit()

        eligible_goal_ids = await reconciliation.list_attention_reminder_goal_ids(
            attention_reminder_after_seconds=REMINDER_AFTER_SECONDS,
            limit=1000,
        )
        assert created.goal.id in eligible_goal_ids
        await reconciliation._record_attention_reminder(
            created.goal.id,
            attention_reminder_after_seconds=REMINDER_AFTER_SECONDS,
        )

        first_reminder = await GoalService.get_goal(created.goal.id)
        first_marker = await ConversationService.get_marker(marker_id)
        assert first_reminder is not None
        assert first_marker is not None
        assert first_reminder.goal.version == waiting.goal.version + 1
        assert first_marker.created_at == episode_started_at
        assert first_marker.updated_at == clock["now"]
        assert first_reminder.goal.extra_metadata["attention_reminders"] == {
            "count": 1,
            "last_sent_at": clock["now"].isoformat(),
            "original_status_message": "Review the draft.",
        }
        assert first_reminder.goal.extra_metadata["waiting_on_artifact"]["artifact_id"] == "artifact_1"
        listed_conversations = await ConversationService.list_conversations(
            metadata_key="ticket_11_test",
            attention_user_id=creator_id,
            viewer_user_id=creator_id,
        )
        listed_conversation = next(item for item in listed_conversations if item.id == conversation_id)
        assert listed_conversation.attention_status == "needs_review"
        assert listed_conversation.active_goal_attention_since == episode_started_at
        async with database.async_session_factory() as session:
            event_result = await session.execute(
                text(
                    """
                        SELECT actor_type, actor_id, from_version, to_version, payload
                        FROM goal_events
                        WHERE goal_id = :goal_id
                        ORDER BY sequence DESC
                        LIMIT 1
                    """
                ),
                {"goal_id": created.goal.id},
            )
            event = event_result.mappings().one()
        assert event["actor_type"] == "system"
        assert event["actor_id"] == "attention_reminder"
        assert event["from_version"] == waiting.goal.version
        assert event["to_version"] == first_reminder.goal.version
        assert event["payload"]["outcome"] == "ask_user"
        eligible_goal_ids = await reconciliation.list_attention_reminder_goal_ids(
            attention_reminder_after_seconds=REMINDER_AFTER_SECONDS,
            limit=1000,
        )
        assert created.goal.id not in eligible_goal_ids

        clock["now"] += timedelta(days=2)
        eligible_goal_ids = await reconciliation.list_attention_reminder_goal_ids(
            attention_reminder_after_seconds=REMINDER_AFTER_SECONDS,
            limit=1000,
        )
        assert created.goal.id in eligible_goal_ids
        await reconciliation._record_attention_reminder(
            created.goal.id,
            attention_reminder_after_seconds=REMINDER_AFTER_SECONDS,
        )
        second_reminder = await GoalService.get_goal(created.goal.id)
        assert second_reminder is not None
        assert second_reminder.goal.current_status_message == "Still waiting on you (5 days): Review the draft."
        assert "Still waiting on you (3 days)" not in second_reminder.goal.current_status_message
        assert second_reminder.goal.extra_metadata["attention_reminders"]["count"] == 2

        resolved = await ConversationService.resolve_attention_markers(
            conversation_id=conversation_id,
            user_id=creator_id,
            marker_ids=[marker_id],
        )
        assert resolved is not None
        after_dismissal = await GoalService.get_goal(created.goal.id)
        assert after_dismissal is not None
        assert "attention_reminders" not in after_dismissal.goal.extra_metadata

        clock["now"] += timedelta(days=1)
        reentered = await GoalService.record_checkpoint(
            created.goal.id,
            GoalCheckpoint(
                expected_version=after_dismissal.goal.version,
                outcome="ask_user",
                actor_type="agent",
                status_message="Answer the new question.",
                attention_marker_kind="needs_reply",
            ),
        )
        reentered_marker = await ConversationService.get_marker(marker_id)
        assert reentered_marker is not None
        assert reentered.goal.version == after_dismissal.goal.version + 1
        assert reentered_marker.kind == "needs_reply"
        assert reentered_marker.created_at == clock["now"]
        assert reentered_marker.updated_at == clock["now"]

        race_episode_started_at = clock["now"] - timedelta(days=3)
        async with database.async_session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE conversation_markers
                    SET created_at = :episode_started_at,
                        updated_at = :episode_started_at
                    WHERE id = :marker_id
                    """
                ),
                {
                    "episode_started_at": race_episode_started_at,
                    "marker_id": marker_id,
                },
            )
            await session.commit()

        record_checkpoint = GoalService.record_checkpoint

        async def _dismiss_before_checkpoint(
            goal_id: str,
            payload: GoalCheckpoint,
            *,
            expected_attention_episode_started_at: datetime | None = None,
        ) -> GoalSnapshot:
            dismissed = await ConversationService.resolve_attention_markers(
                conversation_id=conversation_id,
                user_id=creator_id,
                marker_ids=[marker_id],
            )
            assert dismissed is not None
            return await record_checkpoint(
                goal_id,
                payload,
                expected_attention_episode_started_at=expected_attention_episode_started_at,
            )

        monkeypatch.setattr(GoalService, "record_checkpoint", _dismiss_before_checkpoint)

        with pytest.raises(GoalAttentionEpisodeConflictError):
            await reconciliation._record_attention_reminder(
                created.goal.id,
                attention_reminder_after_seconds=REMINDER_AFTER_SECONDS,
            )

        after_race = await GoalService.get_goal(created.goal.id)
        raced_marker = await ConversationService.get_marker(marker_id)
        assert after_race is not None
        assert raced_marker is not None
        assert after_race.goal.version == reentered.goal.version
        assert "attention_reminders" not in after_race.goal.extra_metadata
        assert raced_marker.state == "resolved"


async def test_stale_continuation_sweep_lists_only_overdue_active_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _goal_database(monkeypatch) as (_database, conversation_id):
        creator_id = f"auth0|{uuid4().hex}"
        created = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective="Wait for the vendor reply",
                created_by_user_id=creator_id,
                actor_type="user",
                actor_id=creator_id,
            )
        )
        now = utc_now_naive()
        overdue, upcoming = [
            await GoalService.create_continuation(
                GoalContinuationCreate(
                    goal_id=created.goal.id,
                    summary=summary,
                    actor_type="agent",
                    actor_id="MainAgent",
                    health_check_at=health_check_at,
                    idempotency_key=f"{summary}-{uuid4().hex}",
                )
            )
            for summary, health_check_at in (
                ("overdue", now - timedelta(hours=1)),
                ("upcoming", now + timedelta(hours=1)),
            )
        ]

        stale = await reconciliation.list_stale_active_continuations(stale_after_seconds=3600, limit=1000)

        stale_ids = {continuation.id for continuation in stale}
        assert overdue.id in stale_ids
        assert upcoming.id not in stale_ids
