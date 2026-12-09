"""Integration tests for the ``record_llm_usage`` outbox handler.

Exercises the end-to-end contract against a real tenant Postgres:
- ``enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload)`` lands a row in
  ``llm_usage_events`` with every column populated from the payload.
- Required attribution-field validation fails loud rather than silently
  defaulting; usage_event_key is required so duplicate accounting writes fail
  visibly instead of being silently accepted.
- Optional attribution columns pass through as NULL when omitted.
- ``metadata`` round-trips through JSONB unchanged.
- Cost columns preserve arbitrary PostgreSQL NUMERIC precision without float drift.

Mirrors the structure of ``test_outbox_service.py``: skipped when
``DATABASE_URL`` isn't configured; each test owns a freshly migrated tenant database.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest
import sqlalchemy as sa

from framework.billing.execution_charges import BillableLineItem, ExecutionCharge
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.database.connection import get_current_tenant, get_database
from framework.services.conversation_info_service import get_conversation_info
from framework.services.outbox_handler_names import HANDLER_RECORD_LLM_USAGE
from framework.services.outbox_handlers import _record_llm_usage
from framework.services.outbox_service import drain_outbox, enqueue_outbox
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("processing_tenant"),
]


async def _fetch_all_rows() -> list[dict]:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                "SELECT tenant_name, user_id, principal_type, agent_id, agent_name, "
                "conversation_id, call_id, usage_event_key, provider, model_name, "
                "input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens, "
                "input_cost_usd, output_cost_usd, cached_cost_usd, cache_write_cost_usd, "
                "total_cost_usd, pricing_version, pricing_basis, duration_ms, success, error_type, metadata, "
                "created_at "
                "FROM llm_usage_events "
                "ORDER BY created_at ASC"
            )
        )
        return [dict(row) for row in result.mappings().all()]


def _minimal_payload(**overrides) -> dict:
    """Full payload with every column populated; callers override as needed."""
    payload = {
        "tenant_name": get_current_tenant(),
        "user_id": "auth0|user-1",
        "principal_type": "human",
        "agent_id": "agent_abc",
        "agent_name": "MainAgent",
        "conversation_id": "conv_xyz",
        "call_id": "call_123",
        "usage_event_key": "usage_test_call_123",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "provider": "anthropic",
        "model_name": "claude-sonnet-4-5-20250929",
        "input_tokens": 1500,
        "output_tokens": 500,
        "cached_tokens": 200,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "input_cost_usd": 0.0045,
        "output_cost_usd": 0.0075,
        "cached_cost_usd": 0.00006,
        "cache_write_cost_usd": 0.0,
        "total_cost_usd": 0.01206,
        "pricing_version": "2026-04-23",
        "pricing_basis": {"service_tier": "default", "rate_tier": "standard"},
        "duration_ms": 1234,
        "success": True,
        "error_type": None,
        "metadata": {"trace_id": "abc123", "stream": True},
        "accounting_contract_version": 1,
    }
    payload.update(overrides)
    total = Decimal(str(payload["total_cost_usd"]))
    component_costs = {
        "input_cost_usd": Decimal(str(payload["input_cost_usd"])),
        "output_cost_usd": Decimal(str(payload["output_cost_usd"])),
        "cached_cost_usd": Decimal(str(payload["cached_cost_usd"])),
        "cache_write_cost_usd": Decimal(str(payload["cache_write_cost_usd"])),
    }
    if sum(component_costs.values(), Decimal(0)) != total:
        raise ValueError("test payload component costs must sum to total_cost_usd")
    lines = tuple(
        BillableLineItem(
            meter=field_name.removesuffix("_cost_usd"),
            quantity=Decimal(1),
            unit="request",
            unit_size=Decimal(1),
            unit_price=amount,
            amount=amount,
            rate_entry_id=f"test-{field_name}",
            dimensions={},
        )
        for field_name, amount in component_costs.items()
        if amount != 0
    ) or (
        BillableLineItem(
            meter="provider_request_total",
            quantity=Decimal(1),
            unit="request",
            unit_size=Decimal(1),
            unit_price=Decimal(0),
            amount=Decimal(0),
            rate_entry_id="test-zero-charge",
            dimensions={},
        ),
    )
    charge = ExecutionCharge(
        source="rate_card",
        source_reference="test-rate-card-2026-04-23",
        currency="USD",
        lines=lines,
        total=total,
    )
    payload.update(
        {
            "billable_line_items": charge.to_payload()["lines"],
            "charge_source": charge.source,
            "charge_currency": charge.currency,
            "charge_digest": charge.digest,
            "charge_source_reference": charge.source_reference,
            "installation_id": "test-installation",
            "billing_scope_id": "test-anthropic-scope",
            "credential_version_id": "test-anthropic-credential-v1",
            "rate_card_id": charge.source_reference,
        }
    )
    return LlmUsageOutboxPayload.decode(payload).to_payload()


@pytest.fixture
def funded_payload(funded_processing_tenant):
    """An outbox delivery can land only after its funded terminal outcome is durable."""
    from dataclasses import replace

    from framework.billing.attempt_funding import AttemptFundingEvidence
    from framework.billing.attempt_price_snapshot import AttemptPriceRate
    from framework.billing.provider_dispatch_attempt import (
        arm_provider_dispatch_attempt,
        prepare_provider_dispatch_finalization_in_session,
    )
    from framework.budget.funder_admission import admit_prepared_attempt
    from tests.fixtures.provider_prices import captured_chat_price_snapshot

    async def prepare(**overrides):
        payload = _minimal_payload(**overrides)
        context, fence, authority = funded_processing_tenant
        tenant = payload["tenant_name"]
        event = LlmUsageOutboxPayload.decode(payload)
        charge = event.execution_charge
        assert charge is not None
        funding = AttemptFundingEvidence(
            tenant_id=tenant,
            context=context,
            captured_at=datetime.now(timezone.utc),
            principal_type=event.principal_type,
            user_id=event.user_id,
        )
        snapshot = replace(
            captured_chat_price_snapshot(ceiling="2"),
            provider=event.provider,
            model_name=event.model_name,
            source_reference=charge.source_reference,
            rates=tuple(
                AttemptPriceRate(
                    meter=line.meter,
                    unit=line.unit,
                    unit_size=line.unit_size,
                    unit_price=line.unit_price,
                    rate_entry_id=line.rate_entry_id,
                )
                for line in charge.lines
            ),
        )
        payload = funding.attribute(replace(event, price_snapshot=snapshot)).to_payload()
        attempt = await arm_provider_dispatch_attempt(
            tenant_id=tenant,
            usage_event_key=event.usage_event_key,
            dispatch_evidence={
                "funding": funding.model_dump(mode="json", by_alias=True),
                "principal_type": payload["principal_type"],
                "provider": payload["provider"],
                "model_name": payload["model_name"],
                "operation": "chat_completion",
                "billing_scope_id": payload["billing_scope_id"],
                "credential_version_id": payload["credential_version_id"],
                "installation_id": payload["installation_id"],
                "request_digest": "b" * 64,
                "price_snapshot": snapshot.to_payload(),
            },
        )
        sessions = (await get_database()).async_session_factory
        await admit_prepared_attempt(sessions, authority, attempt, fence)
        async with sessions() as session, session.begin():
            await prepare_provider_dispatch_finalization_in_session(session, attempt, payload)
        return payload

    return prepare


class TestRecordLlmUsageHandler:
    @pytest.mark.asyncio
    async def test_direct_handler_call_inserts_full_row(self, funded_payload):
        """Calling the handler directly inserts the row — no outbox indirection."""
        await _record_llm_usage(await funded_payload())

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        row = rows[0]
        assert row["tenant_name"] == get_current_tenant()
        assert row["user_id"] == "auth0|user-1"
        assert row["principal_type"] == "human"
        assert row["agent_id"] == "agent_abc"
        assert row["agent_name"] == "MainAgent"
        assert row["conversation_id"] == "conv_xyz"
        assert row["call_id"] == "call_123"
        assert row["usage_event_key"] == "usage_test_call_123"
        assert row["provider"] == "anthropic"
        assert row["model_name"] == "claude-sonnet-4-5-20250929"
        assert row["input_tokens"] == 1500
        assert row["output_tokens"] == 500
        assert row["cached_tokens"] == 200
        assert row["cache_write_tokens"] == 0
        assert row["reasoning_tokens"] == 0
        # Unconstrained NUMERIC round-trips as Decimal from asyncpg.
        assert row["input_cost_usd"] == Decimal("0.00450000")
        assert row["output_cost_usd"] == Decimal("0.00750000")
        assert row["total_cost_usd"] == Decimal("0.01206000")
        assert row["pricing_version"] == "2026-04-23"
        assert row["pricing_basis"] == {"service_tier": "default", "rate_tier": "standard"}
        assert row["duration_ms"] == 1234
        assert row["success"] is True
        assert row["error_type"] is None
        assert row["metadata"] == {"trace_id": "abc123", "stream": True}

    @pytest.mark.asyncio
    async def test_provider_cost_precision_preserves_sub_eight_decimal_charge(self, funded_payload):
        await _record_llm_usage(
            await funded_payload(
                input_cost_usd=0.0000000042,
                output_cost_usd=0,
                cached_cost_usd=0,
                cache_write_cost_usd=0,
                total_cost_usd=0.0000000042,
            )
        )

        rows = await _fetch_all_rows()

        assert rows[0]["input_cost_usd"] == Decimal("0.000000004200")
        assert rows[0]["total_cost_usd"] == Decimal("0.000000004200")

    @pytest.mark.asyncio
    async def test_payload_created_at_controls_landed_usage_timestamp(self, funded_payload):
        occurred_at = datetime(2026, 6, 1, 2, 3, 4, tzinfo=timezone.utc)
        await _record_llm_usage(await funded_payload(created_at=occurred_at.isoformat()))

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        assert rows[0]["created_at"] == occurred_at

    @pytest.mark.asyncio
    async def test_end_to_end_via_outbox_inline_apply(self, funded_payload):
        """Enqueue → inline apply → row in ``llm_usage_events`` + no leftover outbox row."""
        await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, await funded_payload(), apply_inline=True)

        # Inline apply runs via fire_and_forget; wait for the outbox row to clear.
        db = await get_database()
        for _ in range(50):
            await asyncio.sleep(0.05)
            async with db.async_session_factory() as session:
                result = await session.execute(sa.text("SELECT COUNT(*) FROM persistence_outbox"))
                if int(result.scalar_one()) == 0:
                    break

        async with db.async_session_factory() as session:
            result = await session.execute(sa.text("SELECT COUNT(*) FROM persistence_outbox"))
            assert int(result.scalar_one()) == 0, "Outbox row should have been deleted after successful apply"

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        assert rows[0]["call_id"] == "call_123"

    @pytest.mark.asyncio
    async def test_conversation_total_is_exact_and_idempotent(self, funded_payload):
        conversation_id = "conv_usage_rolling_deploy_test"
        payload = await funded_payload(
            conversation_id=conversation_id,
            usage_event_key="usage_conversation_rolling_deploy_test",
            total_cost_usd=0.123456789,
            input_cost_usd=0.123456789,
            output_cost_usd=0,
            cached_cost_usd=0,
            cache_write_cost_usd=0,
        )
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text(
                        "INSERT INTO conversations (id, title, owner_user_id, origin_type) "
                        "VALUES (:id, :title, :owner_user_id, 'user_chat')"
                    ),
                    {
                        "id": conversation_id,
                        "title": "Rolling deploy usage total test",
                        "owner_user_id": canonical_test_user_id("auth0|user-1"),
                    },
                )
                await session.commit()

            await _record_llm_usage(payload)
            await _record_llm_usage(payload)
            await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload, apply_inline=False)

            async with db.async_session_factory() as session:
                total = await session.scalar(
                    sa.text("SELECT total_cost_usd FROM conversations WHERE id = :id"),
                    {"id": conversation_id},
                )
            assert total == Decimal("0.123456789000")
            info = await get_conversation_info(conversation_id)
            assert info is not None
            assert info.total_cost_usd == Decimal("0.123456789000")
        finally:
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text("DELETE FROM conversations WHERE id = :id"),
                    {"id": conversation_id},
                )
                await session.commit()

    @pytest.mark.asyncio
    async def test_null_optional_attribution_columns(self, funded_payload):
        """Optional fields omitted from the payload land as NULL in the row."""
        payload = await funded_payload(
            user_id=None,
            agent_id=None,
            agent_name=None,
            conversation_id=None,
            call_id=None,
            duration_ms=None,
            error_type=None,
            principal_type="system",  # Background task — no user attribution.
        )
        await _record_llm_usage(payload)

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        row = rows[0]
        assert row["user_id"] is None
        assert row["agent_id"] is None
        assert row["agent_name"] is None
        assert row["conversation_id"] is None
        assert row["call_id"] is None
        assert row["duration_ms"] is None
        assert row["error_type"] is None
        assert row["principal_type"] == "system"

    @pytest.mark.asyncio
    async def test_failure_row_records_error_type_and_false_success(self, funded_payload):
        """A failed LLM call still gets a row — ``success=False`` + ``error_type`` populated."""
        payload = await funded_payload(
            success=False,
            error_type="RateLimitError",
            output_tokens=0,
            output_cost_usd=0.0,
            cached_cost_usd=0.0,
            total_cost_usd=0.0045,
        )
        await _record_llm_usage(payload)

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        assert rows[0]["success"] is False
        assert rows[0]["error_type"] == "RateLimitError"

    @pytest.mark.asyncio
    async def test_signed_current_payload_rejects_metadata_removal(self):
        """Exact current events cannot be changed after their digest is created."""
        payload = _minimal_payload()
        del payload["metadata"]
        with pytest.raises(ValueError, match="usage_event_digest"):
            await _record_llm_usage(payload)
        assert await _fetch_all_rows() == []

    @pytest.mark.asyncio
    async def test_duplicate_usage_event_key_is_idempotent(self, funded_payload):
        payload = await funded_payload(usage_event_key="usage_test_duplicate")

        await _record_llm_usage(payload)
        await _record_llm_usage(payload)

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        assert rows[0]["usage_event_key"] == "usage_test_duplicate"

    @pytest.mark.asyncio
    async def test_missing_required_field_raises(self):
        """Payload missing ``model_name`` raises — no silent write."""
        payload = _minimal_payload()
        del payload["model_name"]
        with pytest.raises(KeyError, match="missing required fields"):
            await _record_llm_usage(payload)
        assert await _fetch_all_rows() == []

    @pytest.mark.asyncio
    async def test_missing_usage_event_key_raises(self):
        """Usage events without an idempotency key are rejected."""
        payload = _minimal_payload()
        del payload["usage_event_key"]
        with pytest.raises(KeyError, match="usage_event_key"):
            await _record_llm_usage(payload)
        assert await _fetch_all_rows() == []

    @pytest.mark.asyncio
    async def test_missing_success_flag_raises(self):
        """Writer must declare success/failure — no DB-default fallback."""
        payload = _minimal_payload()
        del payload["success"]
        with pytest.raises(KeyError, match="requires bool 'success'"):
            await _record_llm_usage(payload)
        assert await _fetch_all_rows() == []

    @pytest.mark.asyncio
    async def test_non_dict_metadata_raises(self):
        """``metadata`` must be a dict — we encode via ``json.dumps``."""
        payload = _minimal_payload()
        payload["metadata"] = "not-a-dict"
        with pytest.raises(ValueError, match="'metadata' must be a dict"):
            await _record_llm_usage(payload)
        assert await _fetch_all_rows() == []

    @pytest.mark.asyncio
    async def test_malformed_queued_payload_is_retried_without_landing_usage(self):
        payload = _minimal_payload()
        payload["input_tokens"] = True
        db = await get_database()
        async with db.async_session_factory() as session:
            outbox_id = await session.scalar(
                sa.text(
                    "INSERT INTO persistence_outbox (handler, payload) "
                    "VALUES (:handler, CAST(:payload AS jsonb)) RETURNING id"
                ),
                {"handler": HANDLER_RECORD_LLM_USAGE, "payload": json.dumps(payload)},
            )
            await session.commit()

        assert await drain_outbox(limit=1) == 0

        async with db.async_session_factory() as session:
            retry = (
                (
                    await session.execute(
                        sa.text("SELECT attempts, last_error FROM persistence_outbox WHERE id = :id"),
                        {"id": outbox_id},
                    )
                )
                .mappings()
                .one()
            )
        assert retry["attempts"] == 1
        assert "input_tokens" in retry["last_error"]
        assert await _fetch_all_rows() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("explicit_version", [False, True])
    async def test_legacy_delivery_is_parked_without_losing_payload_or_blocking_current_usage(
        self, funded_payload, explicit_version
    ):
        """An unreplayable pre-cutover charge needs operator action, not endless SQL retries."""
        legacy = _minimal_payload(usage_event_key="usage_legacy_unreplayable")
        for field in (
            "accounting_contract_version",
            "usage_event_digest",
            "billable_line_items",
            "charge_source",
            "charge_currency",
            "charge_digest",
            "charge_source_reference",
            "installation_id",
            "billing_scope_id",
            "credential_version_id",
            "rate_card_id",
        ):
            legacy.pop(field, None)
        if explicit_version:
            legacy["accounting_contract_version"] = 0
        current = await funded_payload(usage_event_key="usage_current_after_legacy")
        db = await get_database()
        async with db.async_session_factory() as session:
            legacy_id = await session.scalar(
                sa.text(
                    "INSERT INTO persistence_outbox (handler, payload, attempts, next_retry_at) "
                    "VALUES (:handler, CAST(:payload AS jsonb), 373, NOW() - INTERVAL '1 hour') RETURNING id"
                ),
                {"handler": HANDLER_RECORD_LLM_USAGE, "payload": json.dumps(legacy)},
            )
            await session.execute(
                sa.text("INSERT INTO persistence_outbox (handler, payload) VALUES (:handler, CAST(:payload AS jsonb))"),
                {"handler": HANDLER_RECORD_LLM_USAGE, "payload": json.dumps(current)},
            )
            await session.commit()

        assert await drain_outbox(limit=2) == 1
        assert await drain_outbox(limit=2) == 0
        async with db.async_session_factory() as session:
            parked = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT id, payload, attempts, state, last_error, "
                            "next_retry_at = 'infinity'::timestamptz AS parked "
                            "FROM persistence_outbox"
                        )
                    )
                )
                .mappings()
                .one()
            )
        assert parked["id"] == legacy_id
        assert parked["payload"] == legacy
        assert parked["attempts"] == 374
        assert parked["parked"] is True
        assert parked["state"] == "terminal"
        assert "accounting_contract_version=1" in parked["last_error"]
        rows = await _fetch_all_rows()
        assert [row["usage_event_key"] for row in rows] == [current["usage_event_key"]]
        assert rows[0]["total_cost_usd"] == Decimal("0.01206")

    @pytest.mark.asyncio
    async def test_recorded_monthly_spend_deduplicates_delivery_and_counts_legacy_pending(self, funded_payload):
        """Diagnostics retain legacy-contract spend; only duplicates and old months drop out.

        The month-to-date sum must never under-count. Rows written under an
        earlier ``accounting_contract_version`` are real money already charged
        to the tenant, so they count exactly like current-contract rows.
        """
        from framework.billing.monthly_spend import month_spend_by_principal

        now = datetime.now(timezone.utc)
        first_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        previous_month = first_of_month - timedelta(seconds=1)
        landed_payload = await funded_payload(
            usage_event_key="usage_deduped",
            total_cost_usd=1.25,
            input_cost_usd=1.25,
            output_cost_usd=0,
            cached_cost_usd=0,
            cache_write_cost_usd=0,
            created_at=now.isoformat(),
        )
        old_pending_payload = _minimal_payload(
            usage_event_key="usage_previous_month_pending",
            total_cost_usd=99.0,
            input_cost_usd=99.0,
            output_cost_usd=0,
            cached_cost_usd=0,
            cache_write_cost_usd=0,
            created_at=previous_month.isoformat(),
        )
        legacy_pending_payload = _minimal_payload(
            usage_event_key="usage_legacy_pending",
            total_cost_usd=88.0,
            input_cost_usd=88.0,
            output_cost_usd=0,
            cached_cost_usd=0,
            cache_write_cost_usd=0,
            created_at=now.isoformat(),
        )
        legacy_pending_payload["accounting_contract_version"] = 0
        for field_name in (
            "usage_event_digest",
            "billable_line_items",
            "charge_source",
            "charge_currency",
            "charge_digest",
            "charge_source_reference",
            "installation_id",
            "billing_scope_id",
            "credential_version_id",
            "rate_card_id",
        ):
            legacy_pending_payload.pop(field_name, None)

        await _record_llm_usage(landed_payload)
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    """
                    WITH landed AS (
                        INSERT INTO persistence_outbox (handler, payload, created_at, next_retry_at)
                        VALUES (:handler, CAST(:landed_payload AS jsonb), NOW(), NOW()) RETURNING id
                    ), landed_usage AS (
                        INSERT INTO persistence_outbox_llm_usage (
                            outbox_id, usage_event_key, usage_tenant_name, usage_user_id,
                            usage_created_at, usage_total_cost_usd
                        )
                        SELECT id, 'usage_deduped', :tenant, 'auth0|user-1', :now, 1.25 FROM landed
                    ), old_pending AS (
                        INSERT INTO persistence_outbox (handler, payload, created_at, next_retry_at)
                        VALUES (:handler, CAST(:old_pending_payload AS jsonb), NOW(), NOW()) RETURNING id
                    ), old_pending_usage AS (
                        INSERT INTO persistence_outbox_llm_usage (
                            outbox_id, usage_event_key, usage_tenant_name, usage_user_id,
                            usage_created_at, usage_total_cost_usd
                        )
                        SELECT id, 'usage_previous_month_pending', :tenant, 'auth0|user-1', :previous_month, 99.0
                        FROM old_pending
                    ), legacy_pending AS (
                        INSERT INTO persistence_outbox (handler, payload, created_at, next_retry_at)
                        VALUES (:handler, CAST(:legacy_pending_payload AS jsonb), NOW(), NOW()) RETURNING id
                    )
                    INSERT INTO persistence_outbox_llm_usage (
                        outbox_id, usage_event_key, usage_tenant_name, usage_user_id,
                        usage_created_at, usage_total_cost_usd
                    )
                    SELECT id, 'usage_legacy_pending', :tenant, 'auth0|user-1', :now, 88.0 FROM legacy_pending
                    """
                ),
                {
                    "handler": HANDLER_RECORD_LLM_USAGE,
                    "landed_payload": json.dumps(landed_payload),
                    "old_pending_payload": json.dumps(old_pending_payload),
                    "legacy_pending_payload": json.dumps(legacy_pending_payload),
                    "tenant": get_current_tenant(),
                    "now": now,
                    "previous_month": previous_month,
                },
            )
            await session.commit()

        db = await get_database()
        async with db.async_session_factory() as session:
            rows = await month_spend_by_principal(session, tenant_name=get_current_tenant(), month_start=first_of_month)
        tenant_spend = sum((row.recorded_cost_usd + row.pending_cost_usd for row in rows), Decimal(0))
        user_spend = sum(
            (row.recorded_cost_usd + row.pending_cost_usd for row in rows if row.user_id == "auth0|user-1"), Decimal(0)
        )
        # 1.25 landed (current contract) + 88 pending
        # outbox (contract 0). The duplicate outbox copy of the landed 1.25 row
        # and the 99.00 row from the previous month are the only exclusions.
        assert tenant_spend == Decimal("89.25")
        assert user_spend == Decimal("89.25")


async def test_financial_only_workers_project_paid_receipts_without_running_foreign_jobs(monkeypatch, funded_payload):
    """Competing financial owners still project exactly once while Redis startup is blocked."""
    from contextlib import asynccontextmanager, suppress
    from unittest.mock import AsyncMock

    from framework.services import outbox_service
    from framework.services.outbox_handler_names import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT
    from framework.workers import funder_recovery_worker as worker
    from tests.integration.test_llm_request_snapshots import _payload as snapshot_payload

    tenant = get_current_tenant()
    callback = AsyncMock()
    monkeypatch.setitem(outbox_service._handlers, "test_foreign_provider_callback", callback)
    usage_key = "usage_financial_only"
    payload = await funded_payload(usage_event_key=usage_key)
    await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload, apply_inline=False)
    await enqueue_outbox(
        HANDLER_RECORD_LLM_REQUEST_SNAPSHOT,
        snapshot_payload(messages=[{"role": "user", "content": "local proof"}], usage_event_key=usage_key),
        apply_inline=False,
    )
    foreign_id = await enqueue_outbox("test_foreign_provider_callback", {}, apply_inline=False)
    cancelled = []

    @asynccontextmanager
    async def connect(*args, **kwargs):
        try:
            yield await asyncio.Future()
        finally:
            cancelled.append(True)

    monkeypatch.setattr(worker.FunderRedisAuthority, "connect", connect)
    tasks = [
        asyncio.create_task(worker.run_funder_recovery_worker("redis://unused", lambda: [tenant])) for _ in range(2)
    ]
    db = await get_database()
    try:
        async with asyncio.timeout(5):
            while True:
                async with db.async_session_factory() as session:
                    pending = await session.scalar(
                        sa.text(
                            "SELECT count(*) FROM persistence_outbox WHERE handler != 'test_foreign_provider_callback'"
                        )
                    )
                if pending == 0:
                    break
                await asyncio.sleep(0.01)
        async with db.async_session_factory() as session:
            rows = (
                (
                    await session.execute(
                        sa.text("SELECT total_cost_usd FROM llm_usage_events WHERE usage_event_key=:key"),
                        {"key": usage_key},
                    )
                )
                .scalars()
                .all()
            )
            assert rows == [Decimal("0.01206")]
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM llm_request_snapshots WHERE usage_event_key=:key"), {"key": usage_key}
                )
                == 1
            )
            foreign = (
                await session.execute(
                    sa.text("SELECT attempts, last_error FROM persistence_outbox WHERE id=CAST(:id AS uuid)"),
                    {"id": str(foreign_id)},
                )
            ).one()
            assert foreign == (0, None)
        callback.assert_not_awaited()
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM llm_request_snapshots WHERE usage_event_key=:key"), {"key": usage_key}
            )
            await session.commit()
    assert len(cancelled) == 2
