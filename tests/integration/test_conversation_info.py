from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import json
import os

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database, set_current_tenant
from framework.services.conversation_info_service import get_conversation_info
from tests.fixtures.principals import canonical_test_user_id
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    canonical_usage_payload_fields,
    truncate_exact_usage_events,
)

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
        await truncate_exact_usage_events(session)
        await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
        await session.execute(sa.text("DELETE FROM persistence_outbox WHERE handler = 'record_llm_usage'"))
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
                # This denormalized legacy total must never be presented as exact spend.
                "total_cost_usd": Decimal("99.00000000"),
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
        landed_params = canonical_usage_params(
            tenant_name=tenant_name,
            created_at=created_at,
            total_cost_usd=Decimal("3.421234567890123456"),
        )
        await session.execute(
            sa.text(
                f"""
                INSERT INTO llm_usage_events (
                    tenant_name, user_id, principal_type, usage_event_key,
                    conversation_id, call_id, provider, model_name,
                    input_tokens, output_tokens, input_cost_usd, output_cost_usd,
                    cached_cost_usd, cache_write_cost_usd, total_cost_usd,
                    pricing_version, pricing_basis, success, created_at,
                    {CANONICAL_USAGE_COLUMNS_SQL}
                ) VALUES (
                    :tenant_name, :user_id, 'human', :usage_event_key,
                    :conversation_id, :call_id, 'openai', 'openai/gpt-exact',
                    1, 1, :total_cost_usd, 0, 0, 0, :total_cost_usd,
                    'provider-rate-card-v1', '{{}}'::jsonb, true, :created_at,
                    {CANONICAL_USAGE_VALUES_SQL}
                )
                """
            ),
            {
                **landed_params,
                "tenant_name": tenant_name,
                "user_id": owner_user_id,
                "usage_event_key": "usage_conversation_info_landed",
                "conversation_id": conversation_id,
                "call_id": "call_conversation_info_landed",
                "total_cost_usd": Decimal("3.421234567890123456"),
                "created_at": created_at,
            },
        )

        exact_pending_payload = {
            "usage_event_key": "usage_conversation_info_pending",
            "tenant_name": tenant_name,
            "user_id": owner_user_id,
            "principal_type": "human",
            "agent_id": None,
            "agent_name": None,
            "conversation_id": conversation_id,
            "call_id": "call_conversation_info_pending",
            "provider": "openai",
            "model_name": "openai/gpt-exact",
            "input_tokens": 1,
            "output_tokens": 1,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "input_cost_usd": "0.120000000000000001",
            "output_cost_usd": "0",
            "cached_cost_usd": "0",
            "cache_write_cost_usd": "0",
            "total_cost_usd": "0.120000000000000001",
            "pricing_version": "provider-rate-card-v1",
            "pricing_basis": {"cost_source": "published_rate"},
            "duration_ms": 1,
            "success": True,
            "error_type": None,
            "metadata": {},
            **canonical_usage_payload_fields(
                tenant_name=tenant_name,
                created_at=created_at,
                total_cost_usd=Decimal("0.120000000000000001"),
            ),
        }
        legacy_pending_payload = {
            "conversation_id": conversation_id,
            "accounting_contract_version": 0,
            "total_cost_usd": "88",
        }
        duplicate_landed_payload = {
            **{
                key: value
                for key, value in exact_pending_payload.items()
                if key
                not in {
                    "billable_line_items",
                    "charge_digest",
                    "charge_source_reference",
                    "rate_card_id",
                }
            },
            **canonical_usage_payload_fields(
                tenant_name=tenant_name,
                created_at=created_at,
                total_cost_usd=Decimal("3.421234567890123456"),
            ),
            "usage_event_key": "usage_conversation_info_landed",
            "input_cost_usd": "3.421234567890123456",
            "total_cost_usd": "3.421234567890123456",
        }
        outbox_budget = canonical_usage_params(tenant_name=tenant_name, created_at=created_at)
        await session.execute(
            sa.text(
                """
                INSERT INTO persistence_outbox (
                    handler, payload, usage_event_key, usage_tenant_name,
                    usage_principal_type, usage_created_at, usage_total_cost_usd,
                    usage_budget_subject_key, usage_attribution_subject_key,
                    usage_budget_period_start
                ) VALUES
                    (
                        'record_llm_usage', CAST(:exact_payload AS jsonb), 'usage_conversation_info_pending',
                        :tenant_name, 'human', :created_at, :exact_cost,
                        :budget_subject_key, :attribution_subject_key, :budget_period_start
                    ),
                    (
                        'record_llm_usage', CAST(:legacy_payload AS jsonb), 'usage_conversation_info_legacy',
                        :tenant_name, 'human', :created_at, 88,
                        :budget_subject_key, :attribution_subject_key, :budget_period_start
                    ),
                    (
                        'record_llm_usage', CAST(:duplicate_payload AS jsonb), 'usage_conversation_info_landed',
                        :tenant_name, 'human', :created_at, :landed_cost,
                        :budget_subject_key, :attribution_subject_key, :budget_period_start
                    )
                """
            ),
            {
                "exact_payload": json.dumps(exact_pending_payload),
                "legacy_payload": json.dumps(legacy_pending_payload),
                "duplicate_payload": json.dumps(duplicate_landed_payload),
                "tenant_name": tenant_name,
                "created_at": created_at,
                "exact_cost": Decimal("0.120000000000000001"),
                "landed_cost": Decimal("3.421234567890123456"),
                **{
                    key: value
                    for key, value in outbox_budget.items()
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
        assert info.total_cost_usd == Decimal("3.541234567890123457")
        assert info.message_count == 2
        assert info.tool_call_count == 1
        assert info.artifact_count == 1
        assert info.duration_seconds == 1122
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM persistence_outbox WHERE handler = 'record_llm_usage'"))
            await truncate_exact_usage_events(session)
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
            await session.commit()
