"""Database regressions for conversation-run compare-and-set transitions."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_naive
from tests.utils.real_data_factory import RealTestDataFactory

_TEST_USER_ID = RealTestDataFactory.create_unique_id("run-owner")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("processing_tenant"),
]


@pytest.fixture
async def run_row(processing_tenant: str):
    suffix = RealTestDataFactory.create_unique_id("run-cas")
    conversation_id = f"run-cas-conversation-{suffix}"
    run_id = f"run-cas-{suffix}"
    old = utc_now_naive() - timedelta(hours=1)
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO conversations (id, title, owner_user_id, created_at, updated_at)
                VALUES (:id, 'Run CAS', :user_id, :old, :old)
                """
            ),
            {"id": conversation_id, "user_id": _TEST_USER_ID, "old": old},
        )
        await session.execute(
            sa.text(
                """
                INSERT INTO conversation_runs (
                    id, conversation_id, user_id, status, started_at, updated_at, extra_metadata
                ) VALUES (:run_id, :conversation_id, :user_id, 'running', :old, :old, '{}'::jsonb)
                """
            ),
            {"run_id": run_id, "conversation_id": conversation_id, "user_id": _TEST_USER_ID, "old": old},
        )
        await session.commit()
    yield run_id, conversation_id
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
        await session.commit()


@pytest.mark.asyncio
async def test_heartbeat_before_stale_cas_preserves_live_run(run_row) -> None:
    run_id, _ = run_row
    stale_snapshot = await ConversationService.get_run(run_id)
    assert stale_snapshot is not None
    assert await ConversationService.refresh_run_activity(run_id) is not None
    assert await ConversationService.reap_orphaned_run(stale_snapshot) is None
    current = await ConversationService.get_run(run_id)
    assert current is not None
    assert current.status == "running"
    assert current.error_info is None


@pytest.mark.asyncio
async def test_first_terminal_outcome_is_immutable(run_row) -> None:
    run_id, _ = run_row
    cancelled = await ConversationService.finalize_run(run_id, status="cancelled")
    assert cancelled is not None
    completed_at = cancelled.completed_at
    updated_at = cancelled.updated_at

    assert await ConversationService.finalize_run(run_id, status="completed") is None
    assert await ConversationService.refresh_run_activity(run_id) is None
    current = await ConversationService.get_run(run_id)
    assert current is not None
    assert current.status == "cancelled"
    assert current.completed_at == completed_at
    assert current.updated_at == updated_at


@pytest.mark.asyncio
async def test_stale_recovery_winner_rejects_delayed_completion(run_row) -> None:
    run_id, _ = run_row
    stale_snapshot = await ConversationService.get_run(run_id)
    assert stale_snapshot is not None
    failed = await ConversationService.reap_orphaned_run(stale_snapshot)
    assert failed is not None
    assert await ConversationService.finalize_run(run_id, status="completed") is None
    current = await ConversationService.get_run(run_id)
    assert current is not None
    assert current.status == "failed"
    assert current.error_info and current.error_info["error_type"] == "OrphanedConversationRun"
    assert current.metadata["orphan_recovered"] is True


@pytest.mark.asyncio
async def test_late_marker_projection_cannot_resurrect_terminal_run(run_row) -> None:
    run_id, conversation_id = run_row
    terminal = await ConversationService.finalize_run(run_id, status="failed", error_info={"error_type": "failed"})
    assert terminal is not None
    marker_id = RealTestDataFactory.create_unique_id("marker")

    await ConversationService.project_marker_and_run_status(
        marker_id=marker_id,
        conversation_id=conversation_id,
        kind="needs_approval",
        marker_state="active",
        run_id=run_id,
        source_type="approval_request",
        source_id="approval-1",
        value={"request_id": "approval-1"},
    )
    await ConversationService.project_marker_and_run_status(
        marker_id=marker_id,
        conversation_id=conversation_id,
        kind="needs_approval",
        marker_state="resolved",
        run_id=run_id,
        source_type="approval_request",
        source_id="approval-1",
        value={"request_id": "approval-1"},
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        resolved_at = await session.scalar(
            sa.text("SELECT resolved_at FROM conversation_markers WHERE id = :marker_id"),
            {"marker_id": marker_id},
        )
    await ConversationService.project_marker_and_run_status(
        marker_id=marker_id,
        conversation_id=conversation_id,
        kind="needs_approval",
        marker_state="resolved",
        run_id=run_id,
        source_type="approval_request",
        source_id="approval-1",
        value={"request_id": "approval-1"},
    )

    current = await ConversationService.get_run(run_id)
    assert current is not None
    assert current.status == "failed"
    assert current.completed_at == terminal.completed_at
    async with db.async_session_factory() as session:
        marker = (
            (
                await session.execute(
                    sa.text("SELECT state, resolved_at FROM conversation_markers WHERE id = :marker_id"),
                    {"marker_id": marker_id},
                )
            )
            .mappings()
            .one()
        )
    assert marker["state"] == "resolved"
    assert marker["resolved_at"] == resolved_at
