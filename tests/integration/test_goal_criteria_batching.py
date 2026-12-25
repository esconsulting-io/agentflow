from __future__ import annotations

from contextlib import asynccontextmanager
import os
from typing import AsyncIterator
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Conversation
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.goal_runs import goal_service as goal_service_module
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import (
    GoalCheckpoint,
    GoalCreate,
    GoalCriterionDraft,
    GoalCriterionUpdate,
    GoalEvidence,
    GoalSnapshot,
)
from agentflow_core.goals.store import GoalStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


class _CriterionMutationCounter:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def record(
        self,
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        normalized = " ".join(statement.lower().split())
        if "insert into goal_criteria" in normalized or "update goal_criteria" in normalized:
            self.statements.append(normalized)

    def reset(self) -> None:
        self.statements.clear()

    def assert_counts(self, *, inserts: int, updates: int) -> None:
        assert sum("insert into goal_criteria" in statement for statement in self.statements) == inserts
        assert sum("update goal_criteria" in statement for statement in self.statements) == updates


@asynccontextmanager
async def _goal_database(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[PostgreSQLSessionPool, str, _CriterionMutationCounter]]:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    conversation_id = f"goal_criteria_batch_{uuid4().hex}"

    async def _get_database() -> PostgreSQLSessionPool:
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
                title="Goal criterion batching integration test",
                extra_metadata={},
            )
        )
        await session.commit()

    assert database.engine is not None
    counter = _CriterionMutationCounter()
    event.listen(database.engine.sync_engine, "before_cursor_execute", counter.record)
    try:
        yield database, conversation_id, counter
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", counter.record)
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM conversations WHERE id = :conversation_id"), {"conversation_id": conversation_id}
            )
            await session.commit()
        await database.close()


def _drafts(count: int, *, prefix: str = "Criterion") -> list[GoalCriterionDraft]:
    return [
        GoalCriterionDraft(title=f"{prefix} {index + 1}", metadata={"input_index": index}) for index in range(count)
    ]


def _evidence(index: int) -> GoalEvidence:
    return GoalEvidence(
        source_type="conversation_part",
        source_id=f"part_{uuid4().hex}",
        summary=f"Criterion evidence {index + 1}",
        metadata={"input_index": index},
    )


async def _create_goal(conversation_id: str, criteria: list[GoalCriterionDraft]) -> GoalSnapshot:
    user_id = f"auth0|{uuid4().hex}"
    return await GoalService.create_goal(
        GoalCreate(
            conversation_id=conversation_id,
            objective="Ship criterion persistence batching without changing goal behavior",
            created_by_user_id=user_id,
            actor_type="user",
            actor_id=user_id,
            criteria=criteria,
        )
    )


async def test_create_goal_batches_duplicate_titles_at_the_50_criterion_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _goal_database(monkeypatch) as (_database, conversation_id, counter):
        criteria = _drafts(50)
        criteria[-1] = GoalCriterionDraft(title=criteria[0].title, metadata={"duplicate_title": True})

        snapshot = await _create_goal(conversation_id, criteria)

        counter.assert_counts(inserts=1, updates=0)
        assert len(snapshot.criteria) == 50
        assert [criterion.ordinal for criterion in snapshot.criteria] == list(range(50))
        assert len({criterion.id for criterion in snapshot.criteria}) == 50
        assert snapshot.criteria[0].title == snapshot.criteria[-1].title
        assert snapshot.criteria[-1].extra_metadata == {"duplicate_title": True}


async def test_add_criteria_batches_50_rows_and_appends_ordinals(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _goal_database(monkeypatch) as (_database, conversation_id, counter):
        created = await _create_goal(conversation_id, _drafts(2, prefix="Existing"))
        original_ids = [criterion.id for criterion in created.criteria]
        counter.reset()

        snapshot = await GoalService.update_goal_criteria(
            created.goal.id,
            expected_version=created.goal.version,
            triggered_by_id=f"call_{uuid4().hex}",
            summary="Append the full supported criterion batch.",
            added_criteria=_drafts(50, prefix="Added"),
        )

        counter.assert_counts(inserts=1, updates=0)
        assert snapshot.goal.version == 2
        assert len(snapshot.criteria) == 52
        assert [criterion.id for criterion in snapshot.criteria[:2]] == original_ids
        assert [criterion.ordinal for criterion in snapshot.criteria] == list(range(52))
        assert [criterion.title for criterion in snapshot.criteria[2:]] == [f"Added {index + 1}" for index in range(50)]


async def test_update_goal_criteria_batches_50_updates_and_preserves_snapshot_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _goal_database(monkeypatch) as (_database, conversation_id, counter):
        created = await _create_goal(conversation_id, _drafts(50))
        updates = [
            GoalCriterionUpdate(
                criterion_id=criterion.id,
                status="satisfied",
                note=f"Satisfied criterion {index + 1}",
                evidence=[_evidence(index)],
                metadata={"updated_index": index},
            )
            for index, criterion in enumerate(reversed(created.criteria))
        ]
        counter.reset()

        snapshot = await GoalService.update_goal_criteria(
            created.goal.id,
            expected_version=created.goal.version,
            triggered_by_id=f"call_{uuid4().hex}",
            summary="Update the full supported criterion batch.",
            criterion_updates=updates,
        )

        counter.assert_counts(inserts=0, updates=1)
        assert snapshot.goal.version == 2
        assert [criterion.id for criterion in snapshot.criteria] == [criterion.id for criterion in created.criteria]
        assert all(criterion.status == "satisfied" for criterion in snapshot.criteria)
        assert [criterion.note for criterion in snapshot.criteria] == [
            f"Satisfied criterion {50 - index}" for index in range(50)
        ]
        assert [criterion.extra_metadata["updated_index"] for criterion in snapshot.criteria] == list(
            reversed(range(50))
        )


async def test_mixed_add_and_update_uses_two_criterion_mutations_and_rolls_back_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _goal_database(monkeypatch) as (_database, conversation_id, counter):
        created = await _create_goal(conversation_id, _drafts(3, prefix="Existing"))
        counter.reset()
        updated = await GoalService.update_goal_criteria(
            created.goal.id,
            expected_version=created.goal.version,
            triggered_by_id=f"call_{uuid4().hex}",
            summary="Add and update criteria together.",
            added_criteria=_drafts(2, prefix="Added"),
            criterion_updates=[
                GoalCriterionUpdate(criterion_id=created.criteria[0].id, status="in_progress"),
                GoalCriterionUpdate(criterion_id=created.criteria[2].id, note="Retained in original ordinal position."),
            ],
        )

        counter.assert_counts(inserts=1, updates=1)
        assert updated.goal.version == 2
        assert [criterion.ordinal for criterion in updated.criteria] == list(range(5))
        assert updated.criteria[0].status == "in_progress"
        assert updated.criteria[2].note == "Retained in original ordinal position."
        before_failure = updated.model_dump(mode="json")

        async def _fail_after_criterion_mutations(*_args: object, **_kwargs: object) -> object:
            raise SQLAlchemyError("forced failure after batched criterion mutations")

        monkeypatch.setattr(
            GoalStore,
            "bump_goal_version_for_criteria_update",
            staticmethod(_fail_after_criterion_mutations),
        )
        counter.reset()
        with pytest.raises(SQLAlchemyError, match="forced failure"):
            await GoalService.update_goal_criteria(
                created.goal.id,
                expected_version=updated.goal.version,
                triggered_by_id=f"call_{uuid4().hex}",
                summary="This mutation must roll back.",
                added_criteria=[GoalCriterionDraft(title="Must not persist")],
                criterion_updates=[GoalCriterionUpdate(criterion_id=created.criteria[1].id, note="Must not persist")],
            )

        counter.assert_counts(inserts=1, updates=1)
        assert (await GoalService.get_goal(created.goal.id)).model_dump(mode="json") == before_failure


async def test_duplicate_updates_preserve_deterministic_existing_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _goal_database(monkeypatch) as (database, conversation_id, counter):
        created = await _create_goal(
            conversation_id,
            [GoalCriterionDraft(title="Duplicate update target", metadata={"original": True})],
        )
        criterion = created.criteria[0]
        first_evidence = _evidence(0)
        second_evidence = _evidence(1)
        counter.reset()

        snapshot = await GoalService.update_goal_criteria(
            created.goal.id,
            expected_version=created.goal.version,
            triggered_by_id=f"call_{uuid4().hex}",
            summary="Apply duplicate criterion updates deterministically.",
            criterion_updates=[
                GoalCriterionUpdate(
                    criterion_id=criterion.id,
                    status="in_progress",
                    note="First note",
                    evidence=[first_evidence],
                    metadata={"first": True},
                ),
                GoalCriterionUpdate(
                    criterion_id=criterion.id,
                    note="Second note",
                    evidence=[second_evidence],
                    metadata={"second": True},
                ),
            ],
        )

        counter.assert_counts(inserts=0, updates=1)
        stored = snapshot.criteria[0]
        assert stored.status == "in_progress"
        assert stored.note == "Second note"
        assert stored.evidence == [second_evidence]
        assert stored.extra_metadata == {"original": True, "second": True}
        async with database.async_session_factory() as session:
            event_payload = (
                await session.execute(
                    text(
                        """
                        SELECT payload
                        FROM goal_events
                        WHERE goal_id = :goal_id
                        ORDER BY sequence DESC
                        LIMIT 1
                        """
                    ),
                    {"goal_id": created.goal.id},
                )
            ).scalar_one()
        assert [item["note"] for item in event_payload["criterion_updates"]] == ["First note", "Second note"]


async def test_checkpoint_batches_50_criterion_updates_without_changing_checkpoint_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _goal_database(monkeypatch) as (_database, conversation_id, counter):
        created = await _create_goal(conversation_id, _drafts(50))
        counter.reset()

        snapshot = await GoalService.record_checkpoint(
            created.goal.id,
            GoalCheckpoint(
                expected_version=created.goal.version,
                outcome="continue",
                actor_type="agent",
                actor_id=f"call_{uuid4().hex}",
                summary="Checkpoint every criterion in one batch.",
                criterion_updates=[
                    GoalCriterionUpdate(
                        criterion_id=criterion.id,
                        status="satisfied",
                        evidence=[_evidence(index)],
                    )
                    for index, criterion in enumerate(created.criteria)
                ],
            ),
        )

        counter.assert_counts(inserts=0, updates=1)
        assert snapshot.goal.status == "in_progress"
        assert snapshot.goal.version == 2
        assert [criterion.id for criterion in snapshot.criteria] == [criterion.id for criterion in created.criteria]
        assert all(criterion.status == "satisfied" for criterion in snapshot.criteria)
        assert all(len(criterion.evidence) == 1 for criterion in snapshot.criteria)
