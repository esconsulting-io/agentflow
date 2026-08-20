from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import os

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database, set_current_tenant
from framework.services.conversation_info_service import get_conversation_info
from tests.fixtures.principals import canonical_test_user_id
from tests.integration.api.canonical_usage_columns import canonical_usage_params

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(os.getenv("TENANT", "syncly"))
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.mark.asyncio
async def test_conversation_info_counts_only_active_visible_messages_and_tools() -> None:
    conversation_id = "conv_info_summary_test"
    created_at = datetime(2026, 7, 26, 12, 0, 0)
    conversation_updated_at = created_at + timedelta(days=1)
    activity_ended_at = created_at + timedelta(minutes=18, seconds=42)
    owner_user_id = canonical_test_user_id("auth0|owner")
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
        await session.execute(
            sa.text("DELETE FROM persistence_outbox WHERE usage_event_key = :event_key"),
            {"event_key": "usage_conversation_info_pending"},
        )
        await session.execute(
            sa.text(
                """
                INSERT INTO conversations (
                    id, title, owner_user_id, total_cost_usd, created_at, updated_at
                ) VALUES (
                    :id, :title, :owner_user_id, :total_cost_usd, :created_at, :updated_at
                )
                """
            ),
            {
                "id": conversation_id,
                "title": "Conversation info summary",
                "owner_user_id": owner_user_id,
                "total_cost_usd": Decimal("3.42123456"),
                "created_at": created_at,
                "updated_at": conversation_updated_at,
            },
        )
        await session.execute(
            sa.text(
                """
                INSERT INTO conversation_parts (
                    id, conversation_id, part_type, seq, content, replaced_at,
                    started_at, completed_at
                ) VALUES
                    ('info_user', :id, 'user', 0, 'Question', NULL, :started_at, NULL),
                    ('info_agent', :id, 'agent_text', 1, 'Answer', NULL, :ended_at, NULL),
                    ('info_tool', :id, 'tool_request', 2, NULL, NULL, :started_at, :ended_at),
                    (
                        'info_replaced_message', :id, 'agent_text', 3, 'Old answer',
                        :replaced_at, :started_at, NULL
                    ),
                    (
                        'info_replaced_tool', :id, 'tool_request', 4, NULL,
                        :replaced_at, :started_at, :ended_at
                    )
                """
            ),
            {
                "id": conversation_id,
                "replaced_at": activity_ended_at,
                "started_at": created_at,
                "ended_at": activity_ended_at,
            },
        )
        await session.execute(
            sa.text(
                """
                INSERT INTO artifact_instances (
                    id, conversation_id, artifact_type, content, state
                ) VALUES (
                    'info-artifact', :id, 'test_artifact',
                    CAST(:content AS jsonb), CAST(:state AS jsonb)
                )
                """
            ),
            {"id": conversation_id, "content": "{}", "state": "{}"},
        )
        tenant_name = os.getenv("TENANT", "syncly")
        await session.execute(
            sa.text(
                """
                INSERT INTO persistence_outbox (
                    handler, payload, usage_event_key, usage_tenant_name,
                    usage_principal_type, usage_created_at, usage_total_cost_usd,
                    usage_budget_subject_key, usage_attribution_subject_key,
                    usage_budget_period_start
                ) VALUES (
                    'record_llm_usage', CAST(:payload AS jsonb), :event_key,
                    :tenant_name, 'human', :created_at, :cost,
                    :budget_subject_key, :attribution_subject_key, :budget_period_start
                )
                """
            ),
            {
                "payload": f'{{"conversation_id": "{conversation_id}"}}',
                "event_key": "usage_conversation_info_pending",
                "tenant_name": tenant_name,
                "created_at": created_at,
                "cost": Decimal("0.12000000"),
                # A queued usage write carries the subject the row will, or the
                # outbox is fenced the same way the table is.
                **{
                    key: value
                    for key, value in canonical_usage_params(tenant_name=tenant_name, created_at=created_at).items()
                    if key
                    in {
                        "budget_subject_key",
                        "attribution_subject_key",
                        "budget_period_start",
                    }
                },
            },
        )
        await session.commit()

    try:
        info = await get_conversation_info(conversation_id)

        assert info is not None
        assert info.owner_user_id == owner_user_id
        assert info.total_cost_usd == Decimal("3.54123456")
        assert info.message_count == 2
        assert info.tool_call_count == 1
        assert info.artifact_count == 1
        assert info.duration_seconds == 1122
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM persistence_outbox WHERE usage_event_key = :event_key"),
                {"event_key": "usage_conversation_info_pending"},
            )
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
            await session.commit()
