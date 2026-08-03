from __future__ import annotations

from contextlib import asynccontextmanager
import os
from types import SimpleNamespace
from typing import AsyncIterator
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text

from framework.database.connection import parse_database_url
from framework.database.migration_models import Conversation, GoalEvent
from framework.database.postgresql import PostgreSQLDatabase
from framework.goals.models import (
    GoalCheckpoint,
    GoalCreate,
    GoalTurnReviewEvidence,
    GoalTurnReviewFinding,
)
from framework.services import goal_service as goal_service_module, goal_turn_review
from framework.services.goal_service import GoalService
from framework.services.goal_turn_review import GoalTurnReviewDecision, review_goal_turn

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@asynccontextmanager
async def _goal_database(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[PostgreSQLDatabase, str]]:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    conversation_id = f"goal_drift_flags_{uuid4().hex}"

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
                title="Goal drift flag integration test",
                extra_metadata={},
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


async def _record_drift(goal_id: str, *, version: int, label: str) -> None:
    await GoalService.record_drift_flag(
        goal_id,
        expected_version=version,
        summary=f"Review note {label}",
        findings=[
            GoalTurnReviewFinding(
                inconsistency=f"Inconsistency {label}",
                recommendation=f"Recommendation {label}",
                evidence=[
                    GoalTurnReviewEvidence(
                        source_type="conversation_part",
                        source_id=f"part_{label}",
                    )
                ],
            )
        ],
        source_event_id=f"conversation_run:{label}",
        idempotency_key=f"goal_turn_review:{label}",
    )


async def test_advisory_review_appends_one_idempotent_flag_without_mutating_goal_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _goal_database(monkeypatch) as (database, conversation_id):
        user_id = f"auth0|{uuid4().hex}"
        initial = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective="Keep the advisory judge out of authoritative goal state",
                created_by_user_id=user_id,
                actor_type="user",
                actor_id=user_id,
            )
        )
        monkeypatch.setattr(
            goal_turn_review.ConversationService,
            "get_conversation_parts",
            AsyncMock(
                return_value=[
                    SimpleNamespace(
                        id="part_agent",
                        part_type="agent_text",
                        parent_call_id=None,
                        extra_metadata={},
                        content="I will monitor this without arming a wait.",
                        call_id="root_1",
                        tool_name=None,
                        status=None,
                        output_data=None,
                        error_info=None,
                    )
                ]
            ),
        )
        decision = GoalTurnReviewDecision(
            drift_detected=True,
            summary="The response promised monitoring without an active wait.",
            findings=[
                GoalTurnReviewFinding(
                    inconsistency="No durable wait is armed.",
                    recommendation="Persist a durable wait.",
                    evidence=[GoalTurnReviewEvidence(source_type="conversation_part", source_id="part_agent")],
                )
            ],
        )
        evaluator = AsyncMock(return_value=decision)
        monkeypatch.setattr(goal_turn_review, "evaluate_goal_turn", evaluator)

        await review_goal_turn(
            conversation_id=conversation_id,
            root_call_id="root_1",
            goal_id=initial.goal.id,
            expected_goal_version=initial.goal.version,
        )
        await review_goal_turn(
            conversation_id=conversation_id,
            root_call_id="root_1",
            goal_id=initial.goal.id,
            expected_goal_version=initial.goal.version,
        )

        current = await GoalService.get_goal(initial.goal.id)
        assert current is not None
        assert current.goal == initial.goal
        assert current.criteria == initial.criteria
        async with database.async_session_factory() as session:
            attention_ids = (
                (
                    await session.execute(
                        text("SELECT id FROM conversation_markers WHERE source_type = 'goal' AND source_id = :goal_id"),
                        {"goal_id": initial.goal.id},
                    )
                )
                .scalars()
                .all()
            )
        assert attention_ids == []
        drift_events = [
            event
            for event in await GoalService.list_recent_events(initial.goal.id, limit=20)
            if event.event_type == "drift_flagged"
        ]
        assert len(drift_events) == 1
        assert drift_events[0].payload["summary"] == decision.summary
        async with database.async_session_factory() as session:
            conversation_metadata = (
                await session.execute(
                    text("SELECT extra_metadata FROM conversations WHERE id = :conversation_id"),
                    {"conversation_id": conversation_id},
                )
            ).scalar_one()
        assert conversation_metadata["active_goal_event_sequence"] == drift_events[0].sequence
        assert evaluator.await_count == 1


async def test_unresolved_drift_flags_survive_timeline_volume_and_clear_after_agent_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _goal_database(monkeypatch) as (database, conversation_id):
        user_id = f"auth0|{uuid4().hex}"
        snapshot = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective="Keep review notes available until the agent records new state",
                created_by_user_id=user_id,
                actor_type="user",
                actor_id=user_id,
            )
        )
        goal_id = snapshot.goal.id
        await _record_drift(goal_id, version=1, label="old")

        async with database.async_session_factory() as session:
            session.add_all(
                [
                    GoalEvent(
                        id=f"gevt_{uuid4().hex}",
                        goal_id=goal_id,
                        conversation_id=conversation_id,
                        sequence=sequence,
                        event_type="continuation_ignored",
                        actor_type="system",
                        actor_id="goal_reconciler",
                        from_version=1,
                        to_version=1,
                        payload={},
                        evidence=[],
                    )
                    for sequence in range(3, 28)
                ]
            )
            await session.commit()

        unresolved = await GoalService.list_unresolved_drift_flags(goal_id)
        assert [event.payload["summary"] for event in unresolved] == ["Review note old"]

        checkpointed = await GoalService.record_checkpoint(
            goal_id,
            GoalCheckpoint(
                expected_version=1,
                outcome="continue",
                actor_type="agent",
                actor_id="call_checkpoint",
                summary="Persisted the corrected plan.",
            ),
        )
        for label in ("new-1", "new-2", "new-3"):
            await _record_drift(goal_id, version=checkpointed.goal.version, label=label)

        unresolved = await GoalService.list_unresolved_drift_flags(goal_id)
        assert [event.payload["summary"] for event in unresolved] == [
            "Review note new-3",
            "Review note new-2",
        ]
