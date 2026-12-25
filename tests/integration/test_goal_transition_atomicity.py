"""Goal mutations and the exact model-facing transcript state share one commit."""

from __future__ import annotations

import asyncio
from importlib import import_module
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from agentflow_core.database import conversation_part_queries
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Conversation
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalCreate, GoalDetailsUpdate
from agentflow_core.goals.store import GoalStore
from agentflow_core.utils.datetime_utils import utc_now_aware

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


@pytest.fixture
async def goal_conversation(processing_tenant):
    db = await get_database()
    conversation_id = f"goal_atomic_{uuid4().hex}"
    async with db.async_session_factory() as session:
        session.add(Conversation(id=conversation_id, owner_user_id="goal-owner", origin_type="user_chat"))
        await session.commit()
    try:
        yield db, conversation_id
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()


def _create(conversation_id):
    return GoalCreate(
        conversation_id=conversation_id,
        objective="Original objective",
        created_by_user_id="goal-owner",
        actor_type="user",
        actor_id="goal-owner",
    )


async def _projection(db, goal_id):
    async with db.async_session_factory() as session:
        return (
            (
                await session.execute(
                    sa.text(
                        "SELECT g.transition_event_part_id,p.content,p.extra_metadata,p.seq FROM goal_runs g "
                        "LEFT JOIN conversation_parts p ON p.id=g.transition_event_part_id WHERE g.id=:id"
                    ),
                    {"id": goal_id},
                )
            )
            .mappings()
            .one()
        )


async def test_goal_mutation_and_rendered_transition_roll_back_together(goal_conversation, monkeypatch):
    db, conversation_id = goal_conversation
    upsert = conversation_part_queries.upsert_system_event_parts

    async def fail_after_insert(*args, **kwargs):
        await upsert(*args, **kwargs)
        raise RuntimeError("storage transaction interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(conversation_part_queries, "upsert_system_event_parts", fail_after_insert)
        with pytest.raises(RuntimeError, match="storage transaction interrupted"):
            await GoalService.create_goal(_create(conversation_id))
    async with db.async_session_factory() as session:
        for table in ("goal_runs", "goal_events", "conversation_parts"):
            assert (
                await session.execute(
                    sa.text(f"SELECT count(*) FROM {table} WHERE conversation_id=:id"), {"id": conversation_id}
                )
            ).scalar_one() == 0

    created = await GoalService.create_goal(_create(conversation_id))
    before = await _projection(db, created.goal.id)
    assert before["transition_event_part_id"] == f"goal_transition_{created.goal.id}_1"
    assert "Original objective" in before["content"]
    changed = await GoalService.update_goal_details(
        created.goal.id,
        GoalDetailsUpdate(
            expected_version=1,
            objective="Revised objective",
            summary="Revise the objective",
            actor_type="user",
            actor_id="goal-owner",
        ),
    )
    after = await _projection(db, changed.goal.id)
    assert "Revised objective" in after["content"]
    assert after["extra_metadata"]["goal_version"] == changed.goal.version == 2
    assert after["seq"] > before["seq"]
    async with db.async_session_factory() as session:
        with pytest.raises(IntegrityError, match="Certified goal transition cannot be overwritten"):
            await session.execute(
                sa.text("UPDATE conversation_parts SET content='stale legacy snapshot' WHERE id=:id"),
                {"id": after["transition_event_part_id"]},
            )
        await session.rollback()
    assert (await _projection(db, changed.goal.id))["content"] == after["content"]


async def test_legacy_writer_invalidates_projection_and_terminal_repair_is_concurrent_safe(goal_conversation):
    db, conversation_id = goal_conversation
    created = await GoalService.create_goal(_create(conversation_id))
    async with db.async_session_factory() as session:
        goal = await GoalStore.fetch_goal_for_update(session, created.goal.id)
        await session.execute(
            sa.text("UPDATE goal_runs SET objective='Legacy writer objective' WHERE id=:id"), {"id": goal.id}
        )
        await GoalStore.append_event(
            session,
            event_type="details_updated",
            goal_id=goal.id,
            conversation_id=conversation_id,
            actor_type="user",
            actor_id="goal-owner",
            from_status=goal.status,
            to_status=goal.status,
            from_version=1,
            to_version=1,
            source_event_id=None,
            idempotency_key=None,
            payload={},
            evidence=[],
            now=utc_now_aware(),
        )
        await session.commit()
    assert (await _projection(db, created.goal.id))["transition_event_part_id"] is None
    assert await GoalService.repair_legacy_goal_transition_events(limit=1) == 1
    assert "Legacy writer objective" in (await _projection(db, created.goal.id))["content"]

    await GoalService.cancel_conversation_goal(conversation_id, user_id="goal-owner")
    migration = import_module("agentflow_core.migrations.versions.0392_atomic_goal_transition")

    def migrate(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, direction)()

    # Retain populated terminal rows/events on the actual preceding schema.
    async with db.engine.begin() as connection:
        await connection.run_sync(migrate, "downgrade")
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("DELETE FROM conversation_parts WHERE conversation_id=:id AND id LIKE 'goal_transition_%'"),
            {"id": conversation_id},
        )
        await session.commit()
    async with db.engine.begin() as connection:
        await connection.run_sync(migrate, "upgrade")
    assert (await _projection(db, created.goal.id))["transition_event_part_id"] is None
    first, second = await asyncio.gather(
        GoalService.repair_legacy_goal_transition_events(limit=1),
        GoalService.repair_legacy_goal_transition_events(limit=1),
    )
    assert sorted((first, second)) == [0, 1]
    repaired = await _projection(db, created.goal.id)
    assert repaired["extra_metadata"]["goal_status"] == "cancelled"
    assert "Legacy writer objective" in repaired["content"]
    assert await GoalService.repair_legacy_goal_transition_events(limit=1) == 0
    async with db.async_session_factory() as session:
        assert (
            await session.execute(
                sa.text("SELECT count(*) FROM conversation_parts WHERE conversation_id=:id"), {"id": conversation_id}
            )
        ).scalar_one() == 1
