"""Timer jobs cannot outlive a failed wait setup or race a missing waiting checkpoint."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.batch.goal_timer_jobs import goal_timer_job_id
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import get_user_id, service_principal_context
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Conversation
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalContinuationCreate, GoalCreate
from agentflow_core.workers import goal_workflow_primitives

pytestmark = [pytest.mark.integration, pytest.mark.database]


@contextmanager
def _application_clock_skew(monkeypatch, days):
    from agentflow_core.utils import datetime_utils

    class ClockType(type):
        def __instancecheck__(cls, value):
            # Advancing the clock must not change datetime type checks used by JSON formatting.
            return isinstance(value, datetime)

    class ApplicationClock(datetime, metaclass=ClockType):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(days=days)

    with monkeypatch.context() as app_clock:
        app_clock.setattr(datetime_utils, "datetime", ApplicationClock)
        yield


@pytest.fixture
async def timer_goal(processing_tenant):
    db = await get_database()
    conversation_id = f"atomic_timer_{uuid4().hex}"
    with service_principal_context(processing_tenant, runtime_budget_context=tenant_budget_context(processing_tenant)):
        owner = get_user_id()
        assert owner is not None
        async with db.async_session_factory() as session:
            session.add(Conversation(id=conversation_id, owner_user_id=owner, origin_type="user_chat"))
            await session.commit()
        snapshot = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective="Wait for the next scheduled check",
                created_by_user_id=owner,
                actor_type="system",
                actor_id="timer_atomic_test",
            )
        )
        try:
            yield db, owner, snapshot
        finally:
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text("DELETE FROM batch_jobs WHERE metadata->'config'->>'conversation_id'=:id"),
                    {"id": conversation_id},
                )
                await session.execute(sa.delete(Conversation).where(Conversation.id == conversation_id))
                await session.commit()


@pytest.mark.parametrize("fault_after", ["timer", "checkpoint"])
async def test_failed_timer_wait_rolls_back_every_intent_and_same_request_can_retry(
    timer_goal, monkeypatch, fault_after
):
    db, owner, initial = timer_goal
    config = {
        "branches": [
            {"id": "soon", "waitType": "timer", "durationValue": 1, "durationUnit": "minutes"},
            {"id": "later", "waitType": "timer", "durationValue": 1, "durationUnit": "hours"},
        ]
    }
    payload = GoalContinuationCreate(
        goal_id=initial.goal.id,
        summary="Wait for either check",
        actor_type="system",
        actor_id="timer_atomic_test",
        wait_kind="wait_for_any",
        idempotency_key="atomic_timer_request",
        metadata={"waitSignature": {"config": config}},
    )
    original_timer = goal_workflow_primitives.enqueue_goal_timer
    original_checkpoint = GoalService._record_checkpoint_in_session

    async def fail_timer(*args, **kwargs):
        await original_timer(*args, **kwargs)
        raise RuntimeError("interrupted after timer insert")

    async def fail_checkpoint(*args, **kwargs):
        await original_checkpoint(*args, **kwargs)
        raise RuntimeError("interrupted after checkpoint write")

    with monkeypatch.context() as fault:
        if fault_after == "timer":
            fault.setattr(goal_workflow_primitives, "enqueue_goal_timer", fail_timer)
        else:
            fault.setattr(GoalService, "_record_checkpoint_in_session", staticmethod(fail_checkpoint))
        with pytest.raises(RuntimeError, match="interrupted after"):
            await goal_workflow_primitives.request_goal_workflow_primitive(
                payload,
                primitive="wait_for_any",
                config=config,
                user_id=owner,
            )
    current = await GoalService.get_goal(initial.goal.id)
    assert (current.goal.status, current.goal.version) == ("in_progress", 1)
    assert current.goal.transition_event_part_id is not None
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM goal_continuations WHERE goal_id=:id"), {"id": initial.goal.id}
            )
            == 0
        )
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM batch_jobs WHERE metadata->'config'->>'goal_id'=:id"),
                {"id": initial.goal.id},
            )
            == 0
        )
        assert (
            await session.scalar(sa.text("SELECT count(*) FROM goal_events WHERE goal_id=:id"), {"id": initial.goal.id})
            == 1
        )
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM conversation_parts WHERE conversation_id=:id"),
                {"id": initial.goal.conversation_id},
            )
            == 1
        )

    prepared = await goal_workflow_primitives.request_goal_workflow_primitive(
        payload,
        primitive="wait_for_any",
        config=config,
        user_id=owner,
    )
    repeated = await goal_workflow_primitives.request_goal_workflow_primitive(
        payload,
        primitive="wait_for_any",
        config=config,
        user_id=owner,
    )
    assert prepared.continuation.id == repeated.continuation.id
    assert prepared.snapshot.goal.status == repeated.snapshot.goal.status == "waiting"
    assert prepared.snapshot.goal.version == repeated.snapshot.goal.version == 2
    assert prepared.continuation.workflow_run_id is None
    async with db.async_session_factory() as session:
        jobs = (
            (
                await session.execute(
                    sa.text("SELECT id,run_after,metadata FROM batch_jobs WHERE metadata->'config'->>'goal_id'=:id"),
                    {"id": initial.goal.id},
                )
            )
            .mappings()
            .all()
        )
    assert {row["id"] for row in jobs} == {
        goal_timer_job_id(prepared.continuation.id, branch) for branch in ("soon", "later")
    }
    by_branch = {row["metadata"]["config"]["branch_id"]: row for row in jobs}
    created_at = prepared.continuation.created_at.replace(tzinfo=timezone.utc)
    assert by_branch["soon"]["run_after"] == created_at + timedelta(minutes=1)
    assert by_branch["later"]["run_after"] == created_at + timedelta(hours=1)
    assert {row["metadata"]["config"]["branch_id"] for row in jobs} == {"soon", "later"}


async def test_interrupted_system_recheck_retries_with_one_job_at_the_persisted_deadline(timer_goal, monkeypatch):
    import asyncio

    from agentflow_core.agents.goal_turn_contract import enforce_goal_turn_contract
    from agentflow_core.utils.datetime_utils import as_utc_aware

    db, _, initial = timer_goal
    goal_id = initial.goal.id
    record_checkpoint = GoalService._record_checkpoint_in_session

    async def cancel_before_commit(*args, **kwargs):
        await record_checkpoint(*args, **kwargs)
        raise asyncio.CancelledError

    with monkeypatch.context() as fault:
        fault.setattr(GoalService, "_record_checkpoint_in_session", staticmethod(cancel_before_commit))
        with pytest.raises(asyncio.CancelledError):
            await enforce_goal_turn_contract(goal_id, "original-turn")
    assert not await GoalService.list_continuations(goal_id)
    async with db.async_session_factory() as session:
        jobs = sa.text("SELECT id, run_after FROM batch_jobs WHERE metadata->'config'->>'goal_id'=:id")
        assert not (await session.execute(jobs, {"id": goal_id})).all()

    scheduled = await enforce_goal_turn_contract(goal_id, "original-turn")
    replay = await enforce_goal_turn_contract(goal_id, "original-turn")
    assert scheduled.goal.status == replay.goal.status == "waiting"
    assert scheduled.goal.version == replay.goal.version == initial.goal.version + 1
    (continuation,) = await GoalService.list_continuations(goal_id)
    assert continuation.wait_kind == "system_recheck"
    assert continuation.expected_fire_at is not None
    async with db.async_session_factory() as session:
        job = (await session.execute(jobs, {"id": goal_id})).one()
    assert job.id == goal_timer_job_id(continuation.id, "system_recheck")
    assert job.run_after == as_utc_aware(continuation.expected_fire_at)


async def test_relative_goal_waits_use_database_time_despite_application_clock_skew(timer_goal, monkeypatch):

    from agentflow_core.database import clock as database_clock

    db, owner, initial = timer_goal
    for days in (-1, 1):
        with _application_clock_skew(monkeypatch, days):
            async with db.async_session_factory() as session:
                await session.execute(sa.text("SET LOCAL TIME ZONE 'America/New_York'"))
                before = await session.scalar(sa.text("SELECT clock_timestamp() AT TIME ZONE 'UTC'"))
                canonical = await database_clock.now_naive(session)
                assert canonical.tzinfo is None and abs((canonical - before).total_seconds()) < 1
            config = {"durationMs": 60000}
            prepared = await goal_workflow_primitives.request_goal_workflow_primitive(
                GoalContinuationCreate(
                    goal_id=initial.goal.id,
                    summary="Wait one database minute",
                    actor_type="system",
                    actor_id="clock_boundary",
                    wait_kind="delay",
                    idempotency_key=f"clock:{days}",
                    metadata={"waitSignature": {"config": config}},
                ),
                primitive="delay",
                config=config,
                user_id=owner,
            )
            async with db.async_session_factory() as session:
                job = (
                    await session.execute(
                        sa.text("SELECT run_after FROM batch_jobs WHERE id=:id"),
                        {
                            "id": goal_timer_job_id(prepared.continuation.id, "delay"),
                        },
                    )
                ).one()
                after = await session.scalar(sa.text("SELECT clock_timestamp() AT TIME ZONE 'UTC'"))
            window = (before.replace(tzinfo=timezone.utc), after.replace(tzinfo=timezone.utc))
            assert window[0] <= prepared.continuation.created_at <= window[1]
            assert window[0] <= prepared.snapshot.goal.updated_at <= window[1]
            assert prepared.continuation.created_at.tzinfo is not None
            assert job.run_after == prepared.continuation.created_at + timedelta(minutes=1)
            assert job.run_after > after.replace(tzinfo=timezone.utc) + timedelta(seconds=55)


async def test_goal_reconciler_due_sets_ignore_application_clock_skew(timer_goal, monkeypatch):

    from agentflow_core.workers import goal_continuation_reconciliation as reconciliation

    db, owner, initial = timer_goal
    async with db.async_session_factory() as session:
        now = await session.scalar(sa.text("SELECT clock_timestamp() AT TIME ZONE 'UTC'"))
    continuations = {}
    for name, health in (("due", now - timedelta(minutes=1)), ("future", now + timedelta(hours=1)), ("legacy", None)):
        continuations[name] = await GoalService.create_continuation(
            GoalContinuationCreate(
                goal_id=initial.goal.id,
                summary=name,
                actor_type="system",
                actor_id="clock_boundary",
                health_check_at=health,
                idempotency_key="due-set:" + name,
            )
        )
    future_conversation = "future_deadline_" + uuid4().hex
    try:
        async with db.async_session_factory() as session, session.begin():
            session.add(Conversation(id=future_conversation, owner_user_id=owner, origin_type="user_chat"))
            await session.execute(
                sa.text("UPDATE goal_continuations SET created_at=:old WHERE id=:id"),
                {
                    "old": (now - timedelta(hours=2)).replace(tzinfo=timezone.utc),
                    "id": continuations["legacy"].id,
                },
            )
            await session.execute(
                sa.text("UPDATE goal_runs SET deadline_at=:due,updated_at=:old WHERE id=:id"),
                {
                    "due": (now - timedelta(minutes=1)).replace(tzinfo=timezone.utc),
                    "old": (now - timedelta(minutes=2)).replace(tzinfo=timezone.utc),
                    "id": initial.goal.id,
                },
            )
        future = await GoalService.create_goal(
            GoalCreate(
                conversation_id=future_conversation,
                objective="Future deadline",
                created_by_user_id=owner,
                actor_type="system",
                actor_id="clock_boundary",
            )
        )
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("UPDATE goal_runs SET deadline_at=:due,updated_at=:old WHERE id=:id"),
                {
                    "due": (now + timedelta(hours=1)).replace(tzinfo=timezone.utc),
                    "old": (now - timedelta(minutes=2)).replace(tzinfo=timezone.utc),
                    "id": future.goal.id,
                },
            )
        import json

        from agentflow_core.database.base import ATTENTION_REMINDERS_METADATA_KEY, GOAL_MARKER_SOURCE_TYPE
        from agentflow_core.database.migration_models import ConversationMarker
        from agentflow_core.goals.conversation_markers import goal_attention_marker_id

        expected = {}
        async with db.async_session_factory() as session, session.begin():
            for goal, age, offset in ((initial.goal, 47, -5), (future.goal, 49, 5.5)):
                sent_at = now - timedelta(hours=age)
                encoded = sent_at.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=offset))).isoformat()
                expected[goal.id] = encoded
                state = {"count": 1, "last_sent_at": encoded, "original_status_message": "Needs review"}
                await session.execute(
                    sa.text(
                        "UPDATE goal_runs SET status='waiting',"
                        "extra_metadata=extra_metadata || CAST(:state AS jsonb) WHERE id=:id"
                    ),
                    {"state": json.dumps({ATTENTION_REMINDERS_METADATA_KEY: state}), "id": goal.id},
                )
                session.add(
                    ConversationMarker(
                        id=goal_attention_marker_id(goal.id),
                        conversation_id=goal.conversation_id,
                        source_type=GOAL_MARKER_SOURCE_TYPE,
                        source_id=goal.id,
                        kind="needs_review",
                        state="active",
                        created_at=now - timedelta(days=3),
                        updated_at=now - timedelta(days=3),
                    )
                )
        for days in (-1, 1):
            with _application_clock_skew(monkeypatch, days):
                stale = await reconciliation.list_stale_active_continuations(stale_after_seconds=3600, limit=20)
                overdue = await reconciliation.list_overdue_goal_ids(limit=20)
                reminders = await reconciliation.list_attention_reminder_goal_ids(
                    attention_reminder_after_seconds=48 * 3600,
                    limit=20,
                )
            assert {row.id for row in stale} == {continuations["due"].id, continuations["legacy"].id}
            assert overdue == [initial.goal.id]
            assert reminders == [future.goal.id]
        stored = await GoalService.get_goal(future.goal.id)
        assert stored.goal.extra_metadata[ATTENTION_REMINDERS_METADATA_KEY]["last_sent_at"] == expected[future.goal.id]
        assert reconciliation._attention_reminder_state(stored).last_sent_at == (now - timedelta(hours=49)).replace(
            tzinfo=timezone.utc
        )
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.delete(Conversation).where(Conversation.id == future_conversation))


async def test_deadline_admission_uses_database_future_and_preserves_http_422(timer_goal, monkeypatch):

    from fastapi import FastAPI
    from fastapi.exceptions import RequestValidationError
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.api_errors import request_validation_error_handler
    from agentflow_core.app.endpoints import conversations
    from agentflow_core.goals.models import GoalDetailsUpdate
    from tests.fixtures.principals import authenticated_principal_fixture

    db, owner, initial = timer_goal
    from agentflow_core.database.connection import require_resolved_tenant_name

    principal = authenticated_principal_fixture(
        user_id=owner,
        principal_type="machine",
        tenant_name=require_resolved_tenant_name(),
        # Conversation writes admit a machine principal only with the conversations scope (route policy).
        token_scopes=["agentflow:conversations"],
    )
    from agentflow_core.conversation_management.conversation_service import ConversationService

    await ConversationService.upsert_grant(
        conversation_id=initial.goal.conversation_id, grantee_type="user", grantee_id=owner, access_level="editor"
    )
    from agentflow_core.models.agent_models import AgentConfig

    agent_id = "clock_goal_" + uuid4().hex
    await AgentCatalogStore(db).create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("UPDATE conversations SET agent_id=:agent WHERE id=:id"),
            {"agent": agent_id, "id": initial.goal.conversation_id},
        )
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_principal] = lambda: principal
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal
    created_conversations = []
    try:
        for days in (-1, 1):
            conversation_id = "clock_deadline_" + uuid4().hex
            created_conversations.append(conversation_id)
            async with db.async_session_factory() as session, session.begin():
                session.add(Conversation(id=conversation_id, owner_user_id=owner, origin_type="user_chat"))
                now = await session.scalar(sa.text("SELECT clock_timestamp() AT TIME ZONE 'UTC'"))
            future, past = now + timedelta(hours=1), now - timedelta(hours=1)
            with _application_clock_skew(monkeypatch, days):
                created = await GoalService.create_goal(
                    GoalCreate(
                        conversation_id=conversation_id,
                        objective="Valid database due date",
                        created_by_user_id=owner,
                        actor_type="system",
                        actor_id="clock_boundary",
                        deadline_at=future,
                    )
                )
                assert created.goal.deadline_at == future.replace(tzinfo=timezone.utc)
                updated = await GoalService.update_goal_details(
                    created.goal.id,
                    GoalDetailsUpdate(
                        expected_version=created.goal.version,
                        actor_type="system",
                        actor_id="clock_boundary",
                        summary="Keep the valid deadline",
                        deadline_at=future,
                    ),
                )
                assert updated.goal.deadline_at == future.replace(tzinfo=timezone.utc)
                initial_current = await GoalService.get_goal(initial.goal.id)
                refreshed = await GoalService.update_goal_details(
                    initial.goal.id,
                    GoalDetailsUpdate(
                        expected_version=initial_current.goal.version,
                        actor_type="system",
                        actor_id="clock_boundary",
                        summary="Expose the canonical due date",
                        deadline_at=future,
                    ),
                )
                version = refreshed.goal.version
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    overview = await client.get(f"/conversations/{initial.goal.conversation_id}/goal")
                    assert overview.status_code == 200, overview.text
                    projected = overview.json()["goal"]
                    assert projected["is_overdue"] is False
                    assert 3590 <= projected["seconds_until_deadline"] <= 3600
                    assert 0 <= projected["elapsed_seconds"] < 30
                    assert projected["deadline_at"] == future.replace(tzinfo=timezone.utc).isoformat()
                    for method, body in (
                        ("POST", {"objective": "Invalid due date", "deadline_at": past.isoformat()}),
                        (
                            "PATCH",
                            {
                                "expected_version": version,
                                "summary": "Invalid due date",
                                "deadline_at": past.isoformat(),
                            },
                        ),
                    ):
                        refused = await client.request(
                            method, f"/conversations/{initial.goal.conversation_id}/goal", json=body
                        )
                        assert refused.status_code == 422, refused.text
                        assert refused.json() == {
                            "request_id": refused.headers["X-Request-ID"],
                            "code": "request_invalid",
                            "message": "Request validation failed.",
                            "details": {
                                "errors": [
                                    {
                                        "type": "value_error",
                                        "loc": ["body", "deadline_at"],
                                        "msg": "Value error, deadline_at must be in the future",
                                    }
                                ]
                            },
                            "detail": [
                                {
                                    "type": "value_error",
                                    "loc": ["body", "deadline_at"],
                                    "msg": "Value error, deadline_at must be in the future",
                                }
                            ],
                        }
                assert (await GoalService.get_goal(initial.goal.id)).goal.version == version
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.delete(Conversation).where(Conversation.id.in_(created_conversations)))


async def test_daily_goal_budget_uses_database_window_despite_application_clock_skew(timer_goal, monkeypatch):
    from agentflow_core.agents.goal_background_run_guard import enforce_goal_background_turn_budget
    from agentflow_core.config import settings
    from agentflow_core.database import clock as database_clock
    from agentflow_core.database.migration_models import ConversationRun

    db, owner, initial = timer_goal
    now = await database_clock.now_naive()
    async with db.async_session_factory() as session:
        for hours in (1, 2, 25, 26):
            root = f"goal_progress_{uuid4().hex}"
            started = now - timedelta(hours=hours)
            session.add(
                ConversationRun(
                    id=root,
                    root_call_id=root,
                    conversation_id=initial.goal.conversation_id,
                    user_id=owner,
                    status="completed",
                    started_at=started,
                    completed_at=started + timedelta(seconds=1),
                )
            )
        await session.commit()
    monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_TOTAL", 50)
    for days in (-1, 1):
        with _application_clock_skew(monkeypatch, days):
            current = await GoalService.get_goal(initial.goal.id)
            monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_PER_DAY", 3)
            assert await enforce_goal_background_turn_budget(current, root_call_id=f"goal_wake_{uuid4().hex}") is None
            monkeypatch.setattr(settings.settings, "GOAL_MAX_BACKGROUND_TURNS_PER_DAY", 2)
            stopped = await enforce_goal_background_turn_budget(current, root_call_id=f"goal_wake_{uuid4().hex}")
            assert stopped is not None
            assert stopped.goal.status == "waiting"
            assert "2 background steps today" in stopped.goal.current_status_message
            event = (await GoalService.list_recent_events(initial.goal.id, limit=1))[0]
            assert event.payload["metadata"]["daily_count"] == 2
            assert event.payload["metadata"]["total_count"] == 4
