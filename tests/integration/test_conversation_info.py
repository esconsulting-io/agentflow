from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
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
    seed_settled_reporting_attempt,
    truncate_exact_usage_events,
)

pytestmark = [
    pytest.mark.integration,
]


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(os.getenv("TENANT", "contoso"))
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
                    id, title, owner_user_id, total_cost_usd, created_at, updated_at, origin_type
                ) VALUES (
                    :id, :title, :owner_user_id, :total_cost_usd, :created_at, :updated_at, 'user_chat'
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
        tenant_name = os.getenv("TENANT", "contoso")
        landed_params = canonical_usage_params(
            tenant_name=tenant_name,
            created_at=created_at,
            total_cost_usd=Decimal("3.421234567890123456"),
        )
        await seed_settled_reporting_attempt(
            session,
            key="usage_conversation_info_landed",
            digest=landed_params["usage_event_digest"],
            tenant=tenant_name,
            subject=landed_params["budget_subject_key"],
            period=landed_params["budget_period_start"],
            provider="openai",
            model="openai/gpt-exact",
            total=Decimal("3.421234567890123456"),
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
                WITH exact AS (
                    INSERT INTO persistence_outbox (handler, payload)
                    VALUES ('record_llm_usage', CAST(:exact_payload AS jsonb)) RETURNING id
                ), exact_usage AS (
                    INSERT INTO persistence_outbox_llm_usage (
                        outbox_id, usage_event_key, usage_tenant_name, usage_principal_type, usage_created_at,
                        usage_total_cost_usd, usage_budget_subject_key, usage_attribution_subject_key,
                        usage_budget_period_start
                    )
                    SELECT id, 'usage_conversation_info_pending', :tenant_name, 'human', :created_at, :exact_cost,
                        :budget_subject_key, :attribution_subject_key, :budget_period_start
                    FROM exact
                ), legacy AS (
                    INSERT INTO persistence_outbox (handler, payload)
                    VALUES ('record_llm_usage', CAST(:legacy_payload AS jsonb)) RETURNING id
                ), legacy_usage AS (
                    INSERT INTO persistence_outbox_llm_usage (
                        outbox_id, usage_event_key, usage_tenant_name, usage_principal_type, usage_created_at,
                        usage_total_cost_usd, usage_budget_subject_key, usage_attribution_subject_key,
                        usage_budget_period_start
                    )
                    SELECT id, 'usage_conversation_info_legacy', :tenant_name, 'human', :created_at, 88,
                        :budget_subject_key, :attribution_subject_key, :budget_period_start
                    FROM legacy
                ), duplicate AS (
                    INSERT INTO persistence_outbox (handler, payload)
                    VALUES ('record_llm_usage', CAST(:duplicate_payload AS jsonb)) RETURNING id
                )
                INSERT INTO persistence_outbox_llm_usage (
                    outbox_id, usage_event_key, usage_tenant_name, usage_principal_type, usage_created_at,
                    usage_total_cost_usd, usage_budget_subject_key, usage_attribution_subject_key,
                    usage_budget_period_start
                )
                SELECT id, 'usage_conversation_info_landed', :tenant_name, 'human', :created_at, :landed_cost,
                    :budget_subject_key, :attribution_subject_key, :budget_period_start
                FROM duplicate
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
        await session.execute(
            sa.text(
                "INSERT INTO conversations (id, owner_user_id, origin_type) "
                "SELECT 'conv_info_unrelated_history_' || number, :owner "
                ", 'user_chat' FROM generate_series(1, 1000) number"
            ),
            {"owner": owner_user_id},
        )
        # These unrelated rows exercise index selectivity without creating another paid attempt.
        await session.execute(
            sa.text(f"""
                INSERT INTO llm_usage_events (
                    tenant_name, principal_type, provider, model_name, pricing_version, usage_event_key,
                    conversation_id, call_id, {CANONICAL_USAGE_COLUMNS_SQL}
                )
                SELECT :tenant_name, 'human', 'openai', 'openai/gpt-exact', 'test-v1',
                       'usage_info_unrelated_' || number, 'conv_info_unrelated_history_' || ((number - 1) % 1000 + 1),
                       'call_info_unrelated_' || number, {CANONICAL_USAGE_VALUES_SQL}
                FROM generate_series(1, 10000) number
            """),
            {"tenant_name": tenant_name, **outbox_budget},
        )
        await session.execute(
            sa.text(
                """
                INSERT INTO llm_usage_adjustments (
                    adjustment_key, usage_event_id, amount_usd, currency,
                    actor_id, reason, adjustment_digest
                )
                SELECT 'info-correction', id, 0.03, 'USD', :actor,
                    'Synthetic conversation spend correction', repeat('a', 64)
                FROM llm_usage_events WHERE usage_event_key = 'usage_conversation_info_landed'
                """
            ),
            {"actor": owner_user_id},
        )
        await session.execute(sa.text("ANALYZE llm_usage_events"))
        await session.commit()

    try:
        # Exercise restart after PostgreSQL retains a real failed concurrent build,
        # then prove a valid retry reuses the index rather than rebuilding it.
        async with db.engine.connect() as connection:

            def migrate(sync):
                context = MigrationContext.configure(sync, opts={"transaction_per_migration": True})
                with context.begin_transaction(_per_migration=True), Operations.context(context):
                    migration = importlib.import_module("migrations.versions.0319_conversation_usage_index")
                    with context.autocommit_block():
                        sync.execute(sa.text("DROP INDEX llm_usage_events_conversation_contract_idx"))
                        sync.execute(
                            sa.text(
                                "CREATE INDEX CONCURRENTLY llm_usage_events_conversation_contract_idx "
                                'ON llm_usage_events (conversation_id COLLATE "C", accounting_contract_version) '
                                "INCLUDE (total_cost_usd, id) WHERE conversation_id IS NOT NULL"
                            )
                        )
                    wrong_oid = sync.scalar(
                        sa.text("SELECT 'llm_usage_events_conversation_contract_idx'::regclass::oid")
                    )
                    with pytest.raises(RuntimeError, match="unexpected definition"):
                        migration.upgrade()
                    assert (
                        sync.scalar(sa.text("SELECT 'llm_usage_events_conversation_contract_idx'::regclass::oid"))
                        == wrong_oid
                    )
                    with context.autocommit_block():
                        sync.execute(sa.text("DROP INDEX CONCURRENTLY llm_usage_events_conversation_contract_idx"))
                        with pytest.raises(sa.exc.IntegrityError):
                            sync.execute(
                                sa.text(
                                    "CREATE UNIQUE INDEX CONCURRENTLY llm_usage_events_conversation_contract_idx "
                                    "ON llm_usage_events (tenant_name)"
                                )
                            )
                    assert migration._index_state()["usable"] is False
                    migration.upgrade()
                    oid = sync.scalar(sa.text("SELECT 'llm_usage_events_conversation_contract_idx'::regclass::oid"))
                    migration.upgrade()
                    assert (
                        sync.scalar(sa.text("SELECT 'llm_usage_events_conversation_contract_idx'::regclass::oid"))
                        == oid
                    )

            await connection.run_sync(migrate)

        statements = []

        def capture(_connection, _cursor, statement, parameters, _context, _executemany):
            if "part_counts.message_count" in statement:
                statements.append((statement, parameters))

        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        try:
            info = await get_conversation_info(conversation_id)
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)

        assert info is not None
        assert info.owner_user_id == owner_user_id
        assert info.total_cost_usd == Decimal("3.571234567890123457")
        assert info.message_count == 2
        assert info.tool_call_count == 1
        assert info.artifact_count == 1
        assert info.duration_seconds == 1122
        assert len(statements) == 1
        async with db.engine.connect() as connection:
            statement, parameters = statements[0]
            plan = (
                await connection.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters)
            ).scalar_one()
        nodes = [plan[0]["Plan"]]
        executed_nodes = []
        ledger_nodes = []
        while nodes:
            node = nodes.pop()
            nodes.extend(node.get("Plans", []))
            if node["Actual Loops"]:
                executed_nodes.append(node)
            if node.get("Relation Name") == "llm_usage_events" and node["Actual Loops"]:
                ledger_nodes.append(node)
        print("CONVERSATION_INFO_INDEX_PLAN=" + json.dumps(plan, separators=(",", ":")))
        assert any(node.get("Index Name") == "llm_usage_events_conversation_contract_idx" for node in executed_nodes), (
            plan
        )
        assert (
            sum(
                (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
                for node in ledger_nodes
            )
            <= 4
        )
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM persistence_outbox WHERE handler = 'record_llm_usage'"))
            await truncate_exact_usage_events(session)
            await session.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
            await session.execute(
                sa.text(
                    "DELETE FROM conversations WHERE id IN ("
                    "SELECT 'conv_info_unrelated_history_' || number FROM generate_series(1, 1000) number)"
                )
            )
            await session.commit()
