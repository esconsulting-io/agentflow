"""Integration tests for the ``record_llm_usage`` outbox handler.

Exercises the end-to-end contract against a real tenant Postgres:
- ``enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload)`` lands a row in
  ``llm_usage_events`` with every column populated from the payload.
- Required attribution-field validation fails loud rather than silently
  defaulting; usage_event_key is required so duplicate accounting writes fail
  visibly instead of being silently accepted.
- Optional attribution columns pass through as NULL when omitted.
- ``metadata`` round-trips through JSONB unchanged.
- Cost columns preserve NUMERIC(14, 8) precision without float drift.

Mirrors the structure of ``test_outbox_service.py``: skipped when
``DATABASE_URL`` isn't configured; truncates the target table before/
after each test for isolation.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database, set_current_tenant
from framework.services.conversation_info_service import get_conversation_info
from framework.services.outbox_handlers import (
    HANDLER_RECORD_LLM_USAGE,
    _record_llm_usage,
)
from framework.services.outbox_service import drain_outbox, enqueue_outbox
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TEST_TENANT = os.getenv("TENANT", "syncly")


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TEST_TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _cleanup_tables():
    """Exercise legacy queued rows only while staged capture is enabled."""
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("UPDATE budget_schema_state SET state = 'capture_ready' WHERE singleton_id = 1"))
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.execute(sa.text("DELETE FROM tenant_month_spend"))
        await session.execute(sa.text("DELETE FROM persistence_outbox"))
        await session.execute(sa.text("DELETE FROM budget_legacy_capture"))
        await session.commit()
    yield
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM llm_usage_events"))
        await session.execute(sa.text("DELETE FROM tenant_month_spend"))
        await session.execute(sa.text("DELETE FROM persistence_outbox"))
        await session.execute(sa.text("DELETE FROM budget_legacy_capture"))
        await session.execute(sa.text("UPDATE budget_schema_state SET state = 'active' WHERE singleton_id = 1"))
        await session.commit()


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
        "tenant_name": TEST_TENANT,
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
    }
    payload.update(overrides)
    return payload


class TestRecordLlmUsageHandler:
    @pytest.mark.asyncio
    async def test_direct_handler_call_inserts_full_row(self):
        """Calling the handler directly inserts the row — no outbox indirection."""
        await _record_llm_usage(_minimal_payload())

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        row = rows[0]
        assert row["tenant_name"] == TEST_TENANT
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
        # NUMERIC(14, 8) round-trips as Decimal from asyncpg.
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
    async def test_payload_created_at_controls_landed_usage_timestamp(self):
        occurred_at = datetime(2026, 6, 1, 2, 3, 4, tzinfo=timezone.utc)
        await _record_llm_usage(_minimal_payload(created_at=occurred_at.isoformat()))

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        assert rows[0]["created_at"] == occurred_at

    @pytest.mark.asyncio
    async def test_end_to_end_via_outbox_inline_apply(self):
        """Enqueue → inline apply → row in ``llm_usage_events`` + no leftover outbox row."""
        await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, _minimal_payload(), apply_inline=True)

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
    async def test_conversation_total_is_exact_and_idempotent(self):
        conversation_id = "conv_usage_rolling_deploy_test"
        payload = _minimal_payload(
            conversation_id=conversation_id,
            usage_event_key="usage_conversation_rolling_deploy_test",
            total_cost_usd=0.123456789,
        )
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text(
                        "INSERT INTO conversations (id, title, owner_user_id) VALUES (:id, :title, :owner_user_id)"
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
            assert total == Decimal("0.12345679")
            info = await get_conversation_info(conversation_id)
            assert info is not None
            assert info.total_cost_usd == Decimal("0.12345679")
        finally:
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text("DELETE FROM conversations WHERE id = :id"),
                    {"id": conversation_id},
                )
                await session.commit()

    @pytest.mark.asyncio
    async def test_null_optional_attribution_columns(self):
        """Optional fields omitted from the payload land as NULL in the row."""
        payload = _minimal_payload(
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
    async def test_failure_row_records_error_type_and_false_success(self):
        """A failed LLM call still gets a row — ``success=False`` + ``error_type`` populated."""
        payload = _minimal_payload(
            success=False,
            error_type="RateLimitError",
            output_tokens=0,
            output_cost_usd=0.0,
            total_cost_usd=0.0045,
        )
        await _record_llm_usage(payload)

        rows = await _fetch_all_rows()
        assert len(rows) == 1
        assert rows[0]["success"] is False
        assert rows[0]["error_type"] == "RateLimitError"

    @pytest.mark.asyncio
    async def test_empty_metadata_defaults_to_empty_jsonb_object(self):
        """Missing ``metadata`` still satisfies the NOT NULL column."""
        payload = _minimal_payload()
        del payload["metadata"]
        await _record_llm_usage(payload)

        rows = await _fetch_all_rows()
        assert rows[0]["metadata"] == {}

    @pytest.mark.asyncio
    async def test_duplicate_usage_event_key_is_idempotent(self):
        payload = _minimal_payload(usage_event_key="usage_test_duplicate")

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
        with pytest.raises(ValueError, match="'metadata' must be a dict"):
            await _record_llm_usage(_minimal_payload(metadata="not-a-dict"))
        assert await _fetch_all_rows() == []

    @pytest.mark.asyncio
    async def test_malformed_queued_payload_is_retried_without_landing_usage(self):
        payload = _minimal_payload(input_tokens=True)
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
    async def test_recorded_monthly_spend_dedupes_landed_usage_and_pending_outbox(self):
        from framework.llm import litellm_service

        now = datetime.now(timezone.utc)
        first_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        previous_month = first_of_month - timedelta(seconds=1)
        landed_payload = _minimal_payload(
            usage_event_key="usage_deduped",
            total_cost_usd=1.25,
            created_at=now.isoformat(),
        )
        old_pending_payload = _minimal_payload(
            usage_event_key="usage_previous_month_pending",
            total_cost_usd=99.0,
            created_at=previous_month.isoformat(),
        )

        await _record_llm_usage(landed_payload)
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    """
                    INSERT INTO persistence_outbox (handler, payload, created_at, next_retry_at)
                    VALUES
                        (:handler, CAST(:landed_payload AS jsonb), NOW(), NOW()),
                        (:handler, CAST(:old_pending_payload AS jsonb), NOW(), NOW())
                    """
                ),
                {
                    "handler": HANDLER_RECORD_LLM_USAGE,
                    "landed_payload": json.dumps(landed_payload),
                    "old_pending_payload": json.dumps(old_pending_payload),
                },
            )
            await session.commit()

        tenant_spend, user_spend = await litellm_service._recorded_monthly_usage_spends(TEST_TENANT, "auth0|user-1")
        assert tenant_spend == pytest.approx(1.25)
        assert user_spend == pytest.approx(1.25)
