"""Disposable PostgreSQL coverage for exact provider-reported cost persistence."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from litellm.exceptions import MidStreamFallbackError
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai import AsyncOpenAI
import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.billing.pricing import apply_provider_reported_total_cost
from framework.billing.provider_dispatch_attempt import (
    arm_provider_dispatch_attempt,
    cancel_provider_dispatch_attempt,
    mark_provider_dispatch_attempt_dispatchable,
)
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.llm import litellm_service as litellm_service_module
from framework.llm.litellm_service import (
    LiteLLMService,
    ProviderChargePlan,
    close_llm_counter_redis,
    record_raw_chat_completion_usage,
)
from framework.observability.usage_context import LLMUsageContext
from framework.services import xai_tts_service
from framework.services.outbox_handlers import (
    HANDLER_RECORD_LLM_USAGE,
    _record_llm_usage,
)
from framework.services.outbox_service import drain_outbox, enqueue_outbox
from framework.services.tenant_llm_service import get_tenant_llm_service
from framework.services.xai_tts_service import (
    XAI_TTS_METER,
    XAI_TTS_MODEL,
    XAI_TTS_OPERATION,
    XAI_TTS_URL,
    XAITTSExecutionPlan,
    synthesize_xai_tts_segment,
)
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
]

PROVIDER_REPORTED_COST = Decimal("0.1234567891234567890123456789")
OPENROUTER_MODEL = "openrouter/deepseek/deepseek-v4-flash"
# Real OpenRouter responses captured from paid calls (2026-09-26), replayed verbatim.
_RECORDED_PROVIDER_RESPONSES = Path(__file__).resolve().parents[1] / "fixtures" / "provider_responses"
_WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    },
}
TEST_REDIS_URL = os.getenv("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


def _receipt_charge_plan(model: str) -> ProviderChargePlan:
    return ProviderChargePlan(
        installation_id="installation-provider-cost-test",
        billing_scope_id="billing-scope-provider-cost-test",
        credential_version_id="credential-version-provider-cost-test",
        provider=model.split("/", 1)[0],
        operation="chat_completion",
        effective_at=datetime(2026, 8, 21, 12, 30, tzinfo=timezone.utc),
        request_dimensions={},
    )


def _rate_card_charge_plan(*, provider: str, model: str) -> ProviderChargePlan:
    effective_at = datetime(2026, 8, 21, 12, 30, tzinfo=timezone.utc)
    rate_card = ProviderRateCard(
        rate_card_id=f"rate-card-{provider}-runtime-test",
        billing_scope_id="billing-scope-provider-cost-test",
        provider=provider,
        source="provider-published-pricing",
        source_version="2026-08-21",
        currency="USD",
        effective_from=effective_at,
        entries=(
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal(1),
                unit_price=Decimal("0.000001"),
            ),
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter="output_tokens",
                unit="token",
                unit_size=Decimal(1),
                unit_price=Decimal("0.000002"),
            ),
        ),
    )
    return ProviderChargePlan(
        installation_id="installation-provider-cost-test",
        billing_scope_id="billing-scope-provider-cost-test",
        credential_version_id=f"credential-version-{provider}-test",
        provider=provider,
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions={},
        rate_card=rate_card,
    )


@pytest_asyncio.fixture(autouse=True)
async def _close_runtime_redis_after_test():
    yield
    await close_llm_counter_redis()


def _runtime_service() -> LiteLLMService:
    return LiteLLMService(default_model=OPENROUTER_MODEL, enable_overhead_monitoring=False)


async def _create_conversation(*, conversation_id: str, owner_user_id: str, title: str) -> None:
    database = await get_database()
    async with database.async_session_factory() as session:
        await session.execute(
            sa.text("INSERT INTO conversations (id, title, owner_user_id) VALUES (:id, :title, :owner_user_id)"),
            {"id": conversation_id, "title": title, "owner_user_id": owner_user_id},
        )
        await session.commit()


async def _install_usage_outbox_delete_audit() -> None:
    """Capture the real durable outbox row before the inline worker deletes it."""
    database = await get_database()
    async with database.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                CREATE TABLE IF NOT EXISTS test_llm_usage_outbox_delete_audit (
                    id uuid PRIMARY KEY,
                    payload jsonb NOT NULL,
                    usage_total_cost_usd numeric,
                    deleted_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
        )
        await session.execute(
            sa.text(
                """
                CREATE OR REPLACE FUNCTION test_capture_llm_usage_outbox_delete()
                RETURNS trigger AS $$
                BEGIN
                    IF OLD.handler = 'record_llm_usage' THEN
                        INSERT INTO test_llm_usage_outbox_delete_audit (
                            id, payload, usage_total_cost_usd
                        ) VALUES (
                            OLD.id, OLD.payload, OLD.usage_total_cost_usd
                        ) ON CONFLICT (id) DO NOTHING;
                    END IF;
                    RETURN OLD;
                END;
                $$ LANGUAGE plpgsql
                """
            )
        )
        await session.execute(
            sa.text("DROP TRIGGER IF EXISTS test_capture_llm_usage_outbox_delete ON persistence_outbox")
        )
        await session.execute(
            sa.text(
                """
                CREATE TRIGGER test_capture_llm_usage_outbox_delete
                AFTER DELETE ON persistence_outbox
                FOR EACH ROW EXECUTE FUNCTION test_capture_llm_usage_outbox_delete()
                """
            )
        )
        await session.commit()


async def _prepare_real_runtime_governance(
    *,
    tenant_id: str,
    updated_by: str,
    monkeypatch: pytest.MonkeyPatch,
    model: str = OPENROUTER_MODEL,
) -> None:
    """Configure the disposable tenant exactly as the real platform request path expects."""
    from framework.billing import budget_reservation_release

    await get_tenant_llm_service().set_model_availability(
        tenant_id,
        disabled_providers=[],
        enabled_models=[model],
        updated_by=canonical_test_user_id(updated_by),
    )
    await litellm_service_module.close_llm_counter_redis()
    monkeypatch.setenv("REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setattr(litellm_service_module, "REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setattr(budget_reservation_release, "REDIS_URL", TEST_REDIS_URL)


async def _assert_runtime_cost_persisted(
    *,
    conversation_id: str,
    usage_event_key: str,
    expected_cost: Decimal,
    expected_input_tokens: int,
    expected_output_tokens: int,
    expected_cached_tokens: int,
    expected_cache_write_tokens: int,
    expected_reasoning_tokens: int,
    expected_stream: bool,
    expected_source_reference: str,
    expected_receipt_source: str,
    funded_processing_tenant,
) -> None:
    await drain_background_tasks(timeout=5.0)
    database = await get_database()
    async with database.async_session_factory() as session:
        outbox_row = (
            (
                await session.execute(
                    sa.text(
                        "SELECT payload, usage_total_cost_usd "
                        "FROM test_llm_usage_outbox_delete_audit "
                        "WHERE payload ->> 'usage_event_key' = :usage_event_key"
                    ),
                    {"usage_event_key": usage_event_key},
                )
            )
            .mappings()
            .one()
        )
        usage_row = (
            (
                await session.execute(
                    sa.text(
                        "SELECT input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens, "
                        "input_cost_usd, output_cost_usd, "
                        "cached_cost_usd, cache_write_cost_usd, total_cost_usd, pricing_basis, metadata, success "
                        "FROM llm_usage_events WHERE usage_event_key = :usage_event_key"
                    ),
                    {"usage_event_key": usage_event_key},
                )
            )
            .mappings()
            .one()
        )
        conversation_total = await session.scalar(
            sa.text("SELECT total_cost_usd FROM conversations WHERE id = :conversation_id"),
            {"conversation_id": conversation_id},
        )
        pending_count = await session.scalar(
            sa.text("SELECT count(*) FROM persistence_outbox WHERE usage_event_key = :usage_event_key"),
            {"usage_event_key": usage_event_key},
        )

    outbox_payload = outbox_row["payload"]
    assert outbox_row["usage_total_cost_usd"] == expected_cost
    assert Decimal(outbox_payload["total_cost_usd"]) == expected_cost
    assert outbox_payload["pricing_basis"]["cost_source"] == "provider_reported_total"
    assert outbox_payload["pricing_basis"]["provider_reported_cost_source"] == expected_receipt_source
    assert outbox_payload["charge_source"] == "provider_receipt"
    assert outbox_payload["charge_source_reference"] == expected_source_reference
    assert outbox_payload.get("installation_id") is None
    assert outbox_payload["billing_scope_id"]
    assert outbox_payload["credential_version_id"]
    assert "rate_card_id" not in outbox_payload
    assert outbox_payload["billable_line_items"] == [
        {
            "amount": str(expected_cost),
            "dimensions": {
                "model_name": OPENROUTER_MODEL,
                "provider": "openrouter",
                "service_tier": "default",
            },
            "meter": "provider_request_total",
            "quantity": "1",
            "rate_entry_id": None,
            "unit": "request",
            "unit_price": str(expected_cost),
            "unit_size": "1",
        }
    ]

    assert usage_row["input_tokens"] == expected_input_tokens
    assert usage_row["output_tokens"] == expected_output_tokens
    assert usage_row["cached_tokens"] == expected_cached_tokens
    assert usage_row["cache_write_tokens"] == expected_cache_write_tokens
    assert usage_row["reasoning_tokens"] == expected_reasoning_tokens
    assert usage_row["total_cost_usd"] == expected_cost
    assert usage_row["success"] is True
    assert usage_row["pricing_basis"] == outbox_payload["pricing_basis"]
    assert usage_row["metadata"]["stream"] is expected_stream
    assert usage_row["metadata"]["reasoning_effort"] is None
    assert usage_row["input_cost_usd"] == 0
    assert usage_row["output_cost_usd"] == 0
    assert usage_row["cached_cost_usd"] == 0
    assert usage_row["cache_write_cost_usd"] == 0
    assert conversation_total == expected_cost
    assert pending_count == 0

    # The retained exact receipt and bounded budget counter have distinct
    # precision. Delivery must settle once and release the entire hold.
    from framework.budget.funder_delivery import deliver_funder_events
    from framework.budget.policy import exact_usd
    from framework.database.connection import get_current_tenant

    _, fence, authority = funded_processing_tenant
    await deliver_funder_events(database.async_session_factory, authority, tenant_id=get_current_tenant())
    state = await authority.read(fence)
    assert state.settled_usd == exact_usd(expected_cost)
    assert state.reserved_usd == 0
    assert state.active_attempts == 0
    assert await deliver_funder_events(database.async_session_factory, authority, tenant_id=get_current_tenant()) == 0


def _provider_cost_payload(*, tenant: str, conversation_id: str, usage_event_key: str) -> dict[str, object]:
    breakdown = {
        "input_cost_usd": 0.001,
        "output_cost_usd": 0.002,
        "cached_cost_usd": 0.0,
        "cache_write_cost_usd": 0.0,
        "total_cost_usd": 0.003,
        "pricing_version": "catalog-snapshot-provider-cost",
        "pricing_basis": {
            "pricing_source": "catalog",
            "catalog_snapshot_id": "catalog-snapshot-provider-cost",
        },
    }
    apply_provider_reported_total_cost(
        breakdown,
        total_cost_usd=PROVIDER_REPORTED_COST,
        source="usage.cost",
    )
    execution_charge = breakdown["execution_charge"]
    charge_payload = execution_charge.to_payload()
    return {
        "usage_event_key": usage_event_key,
        "created_at": datetime(2026, 8, 21, 12, 30, tzinfo=timezone.utc).isoformat(),
        "tenant_name": tenant,
        "user_id": "auth0|provider-cost-test",
        "principal_type": "human",
        "agent_id": "agent_provider_cost_test",
        "agent_name": "MainAgent",
        "conversation_id": conversation_id,
        "call_id": "call_provider_cost_test",
        "provider": "openrouter",
        "model_name": "openrouter/poolside/laguna-s-2.1",
        "input_tokens": 100,
        "output_tokens": 200,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "input_cost_usd": breakdown["input_cost_usd"],
        "output_cost_usd": breakdown["output_cost_usd"],
        "cached_cost_usd": breakdown["cached_cost_usd"],
        "cache_write_cost_usd": breakdown["cache_write_cost_usd"],
        "total_cost_usd": breakdown["total_cost_usd"],
        "pricing_version": breakdown["pricing_version"],
        "pricing_basis": breakdown["pricing_basis"],
        "duration_ms": 321,
        "success": True,
        "error_type": None,
        "metadata": {"provider_response_id": "generation-provider-cost-test"},
        "accounting_contract_version": 1,
        "billable_line_items": charge_payload["lines"],
        "charge_source": charge_payload["source"],
        "charge_currency": charge_payload["currency"],
        "charge_digest": charge_payload["digest"],
        "charge_source_reference": charge_payload["source_reference"],
        "installation_id": "installation-provider-cost-test",
        "billing_scope_id": "billing-scope-provider-cost-test",
        "credential_version_id": "credential-version-provider-cost-test",
    }


@pytest.mark.asyncio
async def test_provider_reported_cost_roundtrips_exactly_and_is_idempotent(processing_tenant: str) -> None:
    database = await get_database()
    suffix = uuid4().hex
    conversation_id = f"conv_provider_cost_{suffix}"
    usage_event_key = f"usage_provider_cost_{suffix}"
    payload = _provider_cost_payload(
        tenant=processing_tenant,
        conversation_id=conversation_id,
        usage_event_key=usage_event_key,
    )

    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=canonical_test_user_id("auth0|provider-cost-test"),
        title="Provider cost persistence integration test",
    )

    first_outbox_id = await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload, apply_inline=False)
    duplicate_outbox_id = await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload, apply_inline=False)
    assert duplicate_outbox_id == first_outbox_id

    async with database.async_session_factory() as session:
        pending = (
            (
                await session.execute(
                    sa.text(
                        "SELECT usage_total_cost_usd, payload -> 'pricing_basis' AS pricing_basis "
                        "FROM persistence_outbox WHERE usage_event_key = :usage_event_key"
                    ),
                    {"usage_event_key": usage_event_key},
                )
            )
            .mappings()
            .one()
        )
    assert pending["usage_total_cost_usd"] == PROVIDER_REPORTED_COST
    assert pending["pricing_basis"] == payload["pricing_basis"]

    assert await drain_outbox(limit=1) == 1
    await _record_llm_usage(payload)

    async with database.async_session_factory() as session:
        usage_rows = (
            (
                await session.execute(
                    sa.text(
                        "SELECT input_cost_usd, output_cost_usd, cached_cost_usd, cache_write_cost_usd, "
                        "total_cost_usd, pricing_basis "
                        "FROM llm_usage_events WHERE usage_event_key = :usage_event_key"
                    ),
                    {"usage_event_key": usage_event_key},
                )
            )
            .mappings()
            .all()
        )
        conversation_total = await session.scalar(
            sa.text("SELECT total_cost_usd FROM conversations WHERE id = :conversation_id"),
            {"conversation_id": conversation_id},
        )
        pending_count = await session.scalar(
            sa.text("SELECT count(*) FROM persistence_outbox WHERE usage_event_key = :usage_event_key"),
            {"usage_event_key": usage_event_key},
        )

    assert len(usage_rows) == 1
    persisted = usage_rows[0]
    # The provider reported only an exact request total. Do not preserve the
    # pre-receipt token allocation as though the provider had supplied it.
    assert persisted["input_cost_usd"] == Decimal("0")
    assert persisted["output_cost_usd"] == Decimal("0")
    assert persisted["cached_cost_usd"] == Decimal("0")
    assert persisted["cache_write_cost_usd"] == Decimal("0")
    assert persisted["total_cost_usd"] == PROVIDER_REPORTED_COST
    assert persisted["pricing_basis"] == payload["pricing_basis"]
    assert persisted["pricing_basis"]["pricing_source"] == "catalog"
    assert persisted["pricing_basis"]["cost_source"] == "provider_reported_total"
    assert persisted["pricing_basis"]["provider_reported_cost_source"] == "usage.cost"
    assert conversation_total == PROVIDER_REPORTED_COST
    assert pending_count == 0


@pytest.mark.asyncio
async def test_month_spend_counter_keeps_the_ledger_cost_to_full_precision(processing_tenant: str) -> None:
    """The counter and the ledger must agree on a cost carrying more than 8dp.

    ``tenant_month_spend`` is maintained by the AFTER INSERT trigger that
    revision ``0208`` installs, copying ``llm_usage_events.total_cost_usd``
    straight across. The counter was created ``NUMERIC(20, 8)`` while ``0211``
    widens the ledger to unconstrained ``NUMERIC``, so leaving the counter
    narrow would make PostgreSQL round every exact provider receipt on its way
    into the counter -- silently, with no error, and only for the rows the
    exact-cost pipeline exists to preserve. The budget preflight reads the
    counter, so that drift would under-count real spend against a cap.
    """
    database = await get_database()
    suffix = uuid4().hex
    conversation_id = f"conv_counter_precision_{suffix}"
    usage_event_key = f"usage_counter_precision_{suffix}"
    payload = _provider_cost_payload(
        tenant=processing_tenant,
        conversation_id=conversation_id,
        usage_event_key=usage_event_key,
    )

    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=canonical_test_user_id("auth0|provider-cost-test"),
        title="Month spend counter precision integration test",
    )

    await _record_llm_usage(payload)

    async with database.async_session_factory() as session:
        # The counter sums every ledger row in its bucket, so the invariant is
        # counter == SUM(ledger) for that bucket, not == this one row. Comparing
        # against a single row would pass or fail on how many sibling tests
        # happened to write to the same tenant/month/principal first.
        row = (
            (
                await session.execute(
                    sa.text(
                        """
                        SELECT
                            (
                                SELECT COALESCE(SUM(ledger.total_cost_usd), 0)
                                FROM llm_usage_events ledger
                                WHERE ledger.tenant_name = bucket.tenant_name
                                  AND DATE_TRUNC('month', ledger.created_at AT TIME ZONE 'UTC')::date
                                      = bucket.month
                                  AND COALESCE(ledger.user_id, '') = bucket.user_id
                                  AND ledger.principal_type = bucket.principal_type
                            ) AS ledger_cost_usd,
                            bucket.total_cost_usd AS counter_cost_usd,
                            (
                                SELECT this_row.total_cost_usd
                                FROM llm_usage_events this_row
                                WHERE this_row.usage_event_key = :usage_event_key
                            ) AS this_row_cost_usd
                        FROM tenant_month_spend bucket
                        JOIN llm_usage_events anchor
                          ON anchor.tenant_name = bucket.tenant_name
                         AND DATE_TRUNC('month', anchor.created_at AT TIME ZONE 'UTC')::date = bucket.month
                         AND COALESCE(anchor.user_id, '') = bucket.user_id
                         AND anchor.principal_type = bucket.principal_type
                        WHERE anchor.usage_event_key = :usage_event_key
                        """
                    ),
                    {"usage_event_key": usage_event_key},
                )
            )
            .mappings()
            .one()
        )

    # 28 decimal places: the assertion is worthless if the fixture cost fits in
    # the counter's original scale, so state that it does not.
    assert -PROVIDER_REPORTED_COST.as_tuple().exponent > 8
    assert row["this_row_cost_usd"] == PROVIDER_REPORTED_COST
    # Exact equality, not approximate: a counter narrower than the ledger would
    # round here and nothing else would notice.
    assert row["counter_cost_usd"] == row["ledger_cost_usd"]
    # And the sum still carries the sub-8dp tail this row contributed.
    assert -row["counter_cost_usd"].as_tuple().exponent > 8


@pytest.mark.asyncio
async def test_provider_dispatch_attempt_lifecycle_is_durable_and_phase_fenced(processing_tenant: str) -> None:
    usage_event_key = f"usage_dispatch_lifecycle_{uuid4().hex}"
    dispatch_evidence = {
        "funding": {
            "tenant_id": processing_tenant,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "context": None,
            "principal_type": "system",
        },
        "provider": "openai",
        "model_name": "openai/gpt-5.4",
        "operation": "chat_completion",
        "provider_request_id": "request-dispatch-lifecycle",
        "installation_id": "installation-dispatch-lifecycle",
        "billing_scope_id": "billing-scope-dispatch-lifecycle",
        "credential_version_id": "credential-version-dispatch-lifecycle",
        "rate_card_id": "rate-card-dispatch-lifecycle",
        "principal_type": "user",
        "reservation_ceiling_usd": "1.00000000",
        "request_digest": "a" * 64,
    }
    attempt = await arm_provider_dispatch_attempt(
        tenant_id=processing_tenant,
        usage_event_key=usage_event_key,
        budget_reservation_release={
            "usage_event_key": usage_event_key,
            "provider": "openai",
            "model_name": "openai/gpt-5.4",
            "reservations": [{"key": "budget-key", "reservation_id": "reservation-id"}],
        },
        dispatch_evidence=dispatch_evidence,
    )
    assert attempt is not None
    database = await get_database()

    async def phase() -> str | None:
        async with database.async_session_factory() as session:
            return await session.scalar(
                sa.text("SELECT phase FROM provider_attempt_evidence WHERE attempt_id = :id"),
                {"id": attempt.attempt_id},
            )

    assert await phase() == "pre_dispatch"
    await mark_provider_dispatch_attempt_dispatchable(attempt)
    assert await phase() == "dispatchable"

    # A dispatched attempt requires explicit no-spend proof; it is never erased.
    with pytest.raises(ValueError, match="no-spend proof"):
        await cancel_provider_dispatch_attempt(attempt)
    assert await phase() == "dispatchable"
    await cancel_provider_dispatch_attempt(attempt, any_phase=True)
    assert await phase() == "rejected"
    async with database.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM provider_attempt_transitions WHERE attempt_id = :id"),
                {"id": attempt.attempt_id},
            )
            == 2
        )


@pytest.mark.asyncio
async def test_openrouter_response_receipt_flows_through_runtime_outbox_and_database(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.context.tool_context import current_auth_principal

    # Keep this test on the explicit worker path. Otherwise the normal inline
    # optimization can win the race after the pending-row assertion and make
    # the subsequent drain count timing-dependent.
    monkeypatch.setattr("framework.services.outbox_service.schedule_outbox_apply", lambda *_args: None)
    database = await get_database()
    suffix = uuid4().hex
    conversation_id = f"conv_openrouter_runtime_{suffix}"
    user_id = canonical_test_user_id("auth0|provider-runtime-test")
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=user_id,
        title="OpenRouter runtime receipt integration test",
    )

    response = SimpleNamespace(
        model="poolside/laguna-s-2.1",
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=200,
            cost=str(PROVIDER_REPORTED_COST),
        ),
    )
    context = SimpleNamespace(
        conversation_id=conversation_id,
        call_id=f"call_openrouter_runtime_{suffix}",
        agent_id="agent_provider_runtime_test",
        agent_name="MainAgent",
    )
    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id="auth0|provider-runtime-test", tenant_name=processing_tenant)
    )
    try:
        await record_raw_chat_completion_usage(
            tenant_id=processing_tenant,
            context=context,
            model="openrouter/poolside/laguna-s-2.1",
            response=response,
            duration_ms=321,
            charge_plan=_receipt_charge_plan("openrouter/poolside/laguna-s-2.1"),
        )
    finally:
        current_auth_principal.reset(principal_token)

    async with database.async_session_factory() as session:
        pending = (
            (
                await session.execute(
                    sa.text(
                        "SELECT usage_total_cost_usd, payload -> 'pricing_basis' AS pricing_basis "
                        "FROM persistence_outbox WHERE payload ->> 'conversation_id' = :conversation_id"
                    ),
                    {"conversation_id": conversation_id},
                )
            )
            .mappings()
            .one()
        )
    assert pending["usage_total_cost_usd"] == PROVIDER_REPORTED_COST
    assert pending["pricing_basis"]["provider_reported_cost_source"] == "usage.cost"

    assert await drain_outbox(limit=1) == 1
    async with database.async_session_factory() as session:
        persisted = (
            (
                await session.execute(
                    sa.text(
                        "SELECT total_cost_usd, pricing_basis FROM llm_usage_events "
                        "WHERE conversation_id = :conversation_id"
                    ),
                    {"conversation_id": conversation_id},
                )
            )
            .mappings()
            .one()
        )
        conversation_total = await session.scalar(
            sa.text("SELECT total_cost_usd FROM conversations WHERE id = :conversation_id"),
            {"conversation_id": conversation_id},
        )

    assert persisted["total_cost_usd"] == PROVIDER_REPORTED_COST
    assert persisted["pricing_basis"]["cost_source"] == "provider_reported_total"
    assert conversation_total == PROVIDER_REPORTED_COST


@pytest.mark.asyncio
async def test_xai_tick_receipt_flows_exactly_through_runtime_outbox_and_database(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.context.tool_context import current_auth_principal

    monkeypatch.setattr("framework.services.outbox_service.schedule_outbox_apply", lambda *_args: None)
    database = await get_database()
    suffix = uuid4().hex
    conversation_id = f"conv_xai_runtime_{suffix}"
    user_id = canonical_test_user_id("auth0|xai-runtime-test")
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=user_id,
        title="xAI runtime tick receipt integration test",
    )
    exact_cost = Decimal("0.0123456789")
    response = SimpleNamespace(
        model="grok-4",
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            cost_in_usd_ticks=123_456_789,
        ),
    )
    context = SimpleNamespace(
        conversation_id=conversation_id,
        call_id=f"call_xai_runtime_{suffix}",
        agent_id="agent_xai_runtime_test",
        agent_name="MainAgent",
    )
    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id="auth0|xai-runtime-test", tenant_name=processing_tenant)
    )
    try:
        await record_raw_chat_completion_usage(
            tenant_id=processing_tenant,
            context=context,
            model="xai/grok-4",
            response=response,
            duration_ms=321,
            charge_plan=_receipt_charge_plan("xai/grok-4"),
        )
    finally:
        current_auth_principal.reset(principal_token)

    async with database.async_session_factory() as session:
        pending = (
            (
                await session.execute(
                    sa.text(
                        "SELECT usage_total_cost_usd, payload -> 'pricing_basis' AS pricing_basis "
                        "FROM persistence_outbox WHERE payload ->> 'conversation_id' = :conversation_id"
                    ),
                    {"conversation_id": conversation_id},
                )
            )
            .mappings()
            .one()
        )
    assert pending["usage_total_cost_usd"] == exact_cost
    assert pending["pricing_basis"]["provider_reported_cost_source"] == "usage.cost_in_usd_ticks"

    assert await drain_outbox(limit=1) == 1
    async with database.async_session_factory() as session:
        persisted = (
            (
                await session.execute(
                    sa.text(
                        "SELECT total_cost_usd, pricing_basis FROM llm_usage_events "
                        "WHERE conversation_id = :conversation_id"
                    ),
                    {"conversation_id": conversation_id},
                )
            )
            .mappings()
            .one()
        )
        conversation_total = await session.scalar(
            sa.text("SELECT total_cost_usd FROM conversations WHERE id = :conversation_id"),
            {"conversation_id": conversation_id},
        )
    assert persisted["total_cost_usd"] == exact_cost
    assert persisted["pricing_basis"]["provider_reported_cost_source"] == "usage.cost_in_usd_ticks"
    assert conversation_total == exact_cost


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("openai", "openai/gpt-5.4"),
        ("anthropic", "anthropic/claude-sonnet-4-6"),
        ("google", "gemini/gemini-2.5-pro"),
        ("bedrock", "bedrock/amazon.nova-pro-v1:0"),
    ],
)
async def test_direct_provider_rate_card_charge_flows_through_runtime_outbox_and_database(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
) -> None:
    """Every direct-provider runtime path must persist the captured card, exact lines, and exact total."""
    from framework.context.tool_context import current_auth_principal

    monkeypatch.setattr("framework.services.outbox_service.schedule_outbox_apply", lambda *_args: None)
    suffix = uuid4().hex
    conversation_id = f"conv_{provider}_rate_card_{suffix}"
    usage_event_key = f"usage_{provider}_rate_card_{suffix}"
    user_id = canonical_test_user_id(f"auth0|{provider}-rate-card-test")
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=user_id,
        title=f"{provider} rate-card runtime integration test",
    )
    response = SimpleNamespace(
        model=model,
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
    )
    context = SimpleNamespace(
        conversation_id=conversation_id,
        call_id=f"call_{provider}_rate_card_{suffix}",
        agent_id=f"agent_{provider}_rate_card_test",
        agent_name="MainAgent",
    )
    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id=f"auth0|{provider}-rate-card-test", tenant_name=processing_tenant)
    )
    try:
        await record_raw_chat_completion_usage(
            tenant_id=processing_tenant,
            context=context,
            model=model,
            response=response,
            duration_ms=321,
            usage_event_key=usage_event_key,
            charge_plan=_rate_card_charge_plan(provider=provider, model=model),
        )
    finally:
        current_auth_principal.reset(principal_token)

    assert await drain_outbox(limit=1) == 1
    database = await get_database()
    async with database.async_session_factory() as session:
        persisted = (
            (
                await session.execute(
                    sa.text(
                        "SELECT total_cost_usd, pricing_basis, billable_line_items, charge_source, "
                        "charge_source_reference, rate_card_id, billing_scope_id, credential_version_id "
                        "FROM llm_usage_events WHERE usage_event_key = :usage_event_key"
                    ),
                    {"usage_event_key": usage_event_key},
                )
            )
            .mappings()
            .one()
        )
        conversation_total = await session.scalar(
            sa.text("SELECT total_cost_usd FROM conversations WHERE id = :conversation_id"),
            {"conversation_id": conversation_id},
        )

    assert persisted["total_cost_usd"] == Decimal("0.00014")
    assert persisted["pricing_basis"]["cost_source"] == "published_rate"
    assert persisted["charge_source"] == "rate_card"
    assert persisted["charge_source_reference"] == f"rate-card-{provider}-runtime-test"
    assert persisted["rate_card_id"] == f"rate-card-{provider}-runtime-test"
    assert persisted["billing_scope_id"] == "billing-scope-provider-cost-test"
    assert persisted["credential_version_id"] == f"credential-version-{provider}-test"
    assert {line["meter"] for line in persisted["billable_line_items"]} == {"input_tokens", "output_tokens"}
    assert sum(Decimal(line["amount"]) for line in persisted["billable_line_items"]) == Decimal("0.00014")
    assert conversation_total == Decimal("0.00014")


def _recorded_response(name: str) -> str:
    return (_RECORDED_PROVIDER_RESPONSES / name).read_text()


def _recorded_terminal_usage(body: str) -> tuple[str, dict]:
    """Return the generation id and usage the provider sent, with JSON numbers kept exact."""
    payloads = [
        json.loads(line.removeprefix("data: "), parse_float=Decimal)
        for line in body.splitlines()
        if line.startswith("data: {")
    ] or [json.loads(body, parse_float=Decimal)]
    terminal = next(payload for payload in reversed(payloads) if payload.get("usage"))
    return terminal["id"], terminal["usage"]


async def _replay_provider_http(
    monkeypatch: pytest.MonkeyPatch,
    body: str | AsyncIterator[bytes],
    *,
    stream: bool,
    provider: Literal["openai", "openrouter"] = "openrouter",
) -> list[dict]:
    """Serve one recorded provider body at the HTTP boundary; LiteLLM parses it for real."""
    sent: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        content_type = "text/event-stream" if stream else "application/json"
        content = body.encode() if isinstance(body, str) else body
        return httpx.Response(200, headers={"content-type": content_type}, content=content)

    handler = AsyncHTTPHandler()
    await handler.close()
    handler.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    # The actual LiteLLM adapters have distinct client protocols. Keep both
    # provider SDKs real and replace only their HTTP transport.
    client = AsyncOpenAI(api_key="test-openai-key", http_client=handler.client) if provider == "openai" else handler
    monkeypatch.setattr(litellm_service_module, "_install_shared_http_client_for_request", lambda **_: client)
    monkeypatch.setenv(f"{provider.upper()}_API_KEY", f"test-{provider}-key")
    return sent


async def _run_recorded_openrouter_turn(
    *,
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
    body: str | AsyncIterator[bytes],
    stream: bool,
    suffix: str,
    close_after_first_chunk: bool = False,
) -> tuple[str, str, list[dict]]:
    """Drive one tool-calling turn through the real runtime against a recorded response."""
    from framework.context.tool_context import current_auth_principal

    conversation_id = f"conv_openrouter_recorded_{suffix}"
    usage_event_key = f"usage_openrouter_recorded_{suffix}"
    user_id = "auth0|provider-recorded-test"
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=canonical_test_user_id(user_id),
        title="OpenRouter recorded-response accounting integration test",
    )
    await _install_usage_outbox_delete_audit()
    await _prepare_real_runtime_governance(tenant_id=processing_tenant, updated_by=user_id, monkeypatch=monkeypatch)
    sent = await _replay_provider_http(monkeypatch, body, stream=stream)
    context = SimpleNamespace(
        conversation_id=conversation_id,
        call_id=f"call_openrouter_recorded_{suffix}",
        agent_id="agent_provider_recorded_test",
        agent_name="MainAgent",
    )
    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(
            user_id=user_id, tenant_name=processing_tenant, runtime_budget_context=funded_processing_tenant[0]
        )
    )
    try:
        result = await _runtime_service().create_chat_completion(
            messages=[{"role": "user", "content": "What is the weather in Paris? Use the tool."}],
            model=OPENROUTER_MODEL,
            temperature=0.0,
            stream=stream,
            tools=[_WEATHER_TOOL],
            max_tokens=300,
            tenant_id=processing_tenant,
            context=context,
            usage_event_key=usage_event_key,
        )
        if close_after_first_chunk:
            await result.__anext__()
            await result.aclose()
        elif stream:
            _ = [chunk async for chunk in result]
    finally:
        current_auth_principal.reset(principal_token)
    return conversation_id, usage_event_key, sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "stream", "close_after_first_chunk", "receipt_source"),
    [
        ("openrouter_deepseek_v4_flash_nonstream_tool_call.json", False, False, "chat_response.usage.cost"),
        ("openrouter_deepseek_v4_flash_stream_tool_call.sse", True, False, "chat_stream.usage.cost"),
        ("openrouter_deepseek_v4_flash_stream_tool_call.sse", True, True, "chat_stream.usage.cost"),
    ],
    ids=["non_stream", "stream", "stream_closed_after_first_chunk"],
)
async def test_recorded_openrouter_tool_call_settles_its_exact_receipt(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
    fixture: str,
    stream: bool,
    close_after_first_chunk: bool,
    receipt_source: str,
) -> None:
    """A real OpenRouter response settles at exactly the cost OpenRouter reported.

    Catches the streamed receipt being lost inside LiteLLM's stream wrapper
    (which rebuilds every chunk and synthesizes the final usage chunk without
    ``cost``): the turn then failed with ``ProviderCostReceiptMissingError`` and
    real provider spend went unrecorded. The early-close case catches the
    terminal drain reading to the end of the stream yet discarding the receipt
    it found there.
    """
    body = _recorded_response(fixture)
    generation_id, usage = _recorded_terminal_usage(body)
    conversation_id, usage_event_key, sent = await _run_recorded_openrouter_turn(
        processing_tenant=processing_tenant,
        funded_processing_tenant=funded_processing_tenant,
        monkeypatch=monkeypatch,
        body=body,
        stream=stream,
        suffix=uuid4().hex,
        close_after_first_chunk=close_after_first_chunk,
    )

    assert [request["usage"] for request in sent] == [{"include": True}]
    await _assert_runtime_cost_persisted(
        conversation_id=conversation_id,
        usage_event_key=usage_event_key,
        expected_cost=usage["cost"],
        expected_input_tokens=usage["prompt_tokens"],
        expected_output_tokens=usage["completion_tokens"],
        expected_cached_tokens=usage["prompt_tokens_details"]["cached_tokens"],
        expected_cache_write_tokens=usage["prompt_tokens_details"]["cache_write_tokens"],
        expected_reasoning_tokens=usage["completion_tokens_details"]["reasoning_tokens"],
        expected_stream=stream,
        expected_source_reference=generation_id,
        expected_receipt_source=receipt_source,
        funded_processing_tenant=funded_processing_tenant,
    )


@pytest.mark.asyncio
async def test_partial_direct_provider_stream_keeps_estimated_charge_unknown_and_exact_hold(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted priced stream never turns its estimate into measured spend.

    Real provider parsing, admission, writer and persistence must retain the
    admitted hold. The durable reason distinguishes this writer branch from
    streams that never produced enough evidence to construct an estimate.
    """
    from config import settings as config
    from framework.budget.funder_delivery import deliver_funder_events
    from framework.budget.policy import exact_usd
    from framework.context.tool_context import current_auth_principal

    model = "openai/gpt-5.4-mini"
    suffix = uuid4().hex
    conversation_id = f"conv_partial_estimate_{suffix}"
    usage_event_key = f"usage_partial_estimate_{suffix}"
    user_id = "auth0|partial-estimate-test"
    _, fence, authority = funded_processing_tenant
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=canonical_test_user_id(user_id),
        title="Interrupted direct-provider accounting",
    )
    await _install_usage_outbox_delete_audit()
    await _prepare_real_runtime_governance(
        tenant_id=processing_tenant,
        updated_by=user_id,
        monkeypatch=monkeypatch,
        model=model,
    )
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    admitted = []

    async def interrupted_stream() -> AsyncIterator[bytes]:
        admitted.append(await authority.read(fence))
        chunk = {
            "id": "chatcmpl-partial-estimate",
            "object": "chat.completion.chunk",
            "created": 1770000000,
            "model": "gpt-5.4-mini",
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "Partial answer"}, "finish_reason": None}
            ],
        }
        yield f"data: {json.dumps(chunk)}\n\n".encode()
        raise httpx.ReadError("controlled partial provider disconnect")

    sent = await _replay_provider_http(monkeypatch, interrupted_stream(), stream=True, provider="openai")
    context = SimpleNamespace(
        conversation_id=conversation_id,
        call_id=f"call_partial_estimate_{suffix}",
        agent_id="agent_partial_estimate_test",
        agent_name="MainAgent",
    )
    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(
            user_id=user_id,
            tenant_name=processing_tenant,
            runtime_budget_context=funded_processing_tenant[0],
        )
    )
    try:
        with pytest.raises(MidStreamFallbackError, match="controlled partial provider disconnect"):
            stream = await LiteLLMService(default_model=model, enable_overhead_monitoring=False).create_chat_completion(
                messages=[{"role": "user", "content": "Explain the accounting invariant."}],
                model=model,
                temperature=0.0,
                stream=True,
                max_tokens=300,
                tenant_id=processing_tenant,
                context=context,
                usage_event_key=usage_event_key,
            )
            _ = [chunk async for chunk in stream]
    finally:
        current_auth_principal.reset(principal_token)
    await drain_background_tasks(timeout=5.0)
    database = await get_database()
    await deliver_funder_events(database.async_session_factory, authority, tenant_id=processing_tenant)
    async with database.async_session_factory() as session:
        attempt = (
            (
                await session.execute(
                    sa.text(
                        "SELECT attempt_id, phase, reserved_ceiling_usd FROM provider_attempt_evidence "
                        "WHERE usage_event_key = :key"
                    ),
                    {"key": usage_event_key},
                )
            )
            .mappings()
            .one()
        )
        transitions = (
            (
                await session.execute(
                    sa.text(
                        "SELECT phase, payload FROM provider_attempt_transitions "
                        "WHERE attempt_id = :id ORDER BY created_at"
                    ),
                    {"id": attempt["attempt_id"]},
                )
            )
            .mappings()
            .all()
        )
        usage_payloads = await session.scalar(
            sa.text(
                "SELECT (SELECT count(*) FROM persistence_outbox WHERE usage_event_key = :key)"
                " + (SELECT count(*) FROM llm_usage_events WHERE usage_event_key = :key)"
                " + (SELECT count(*) FROM test_llm_usage_outbox_delete_audit "
                "WHERE payload ->> 'usage_event_key' = :key)"
            ),
            {"key": usage_event_key},
        )
        conversation_total = await session.scalar(
            sa.text("SELECT total_cost_usd FROM conversations WHERE id = :id"), {"id": conversation_id}
        )
    state = await authority.read(fence)
    assert len(sent) == len(admitted) == 1
    assert attempt["phase"] == "unknown"
    assert [(row["phase"], row["payload"].get("reason")) for row in transitions] == [
        ("dispatchable", None),
        ("unknown", "estimated_charge_not_measured"),
    ]
    ceiling = exact_usd(attempt["reserved_ceiling_usd"])
    assert ceiling > 0
    for observed in (admitted[0], state):
        assert (observed.settled_usd, observed.reserved_usd, observed.active_attempts) == (0, ceiling, 1)
    assert usage_payloads == 0
    assert conversation_total == 0


@pytest.mark.asyncio
async def test_recorded_openrouter_turn_without_its_receipt_is_an_unknown_charge_that_keeps_its_hold(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dispatched turn whose provider omitted its charge is uncertain spend, not a refusal.

    Catches the missing receipt being classified ``model_policy`` (evaluations read
    that as "nothing was sent" and reported the paid attempt as failed at $0),
    an estimate being settled into the ledger as though it were the charge, and
    the hold being released while the charge is unknown.
    """
    from framework.budget.funder_delivery import deliver_funder_events
    from framework.budget.policy import exact_usd
    from framework.services.agent_chat_error_classifier import classify_agent_chat_error

    recorded = _recorded_response("openrouter_deepseek_v4_flash_stream_tool_call.sse")
    _, usage = _recorded_terminal_usage(recorded)
    without_receipt = recorded.replace(f'"cost":{usage["cost"]},', "")
    assert without_receipt != recorded

    suffix = uuid4().hex
    with pytest.raises(litellm_service_module.ProviderChargeUnknownError) as raised:
        await _run_recorded_openrouter_turn(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
            body=without_receipt,
            stream=True,
            suffix=suffix,
        )
    await drain_background_tasks(timeout=5.0)

    _, fence, authority = funded_processing_tenant
    database = await get_database()
    await deliver_funder_events(database.async_session_factory, authority, tenant_id=processing_tenant)
    async with database.async_session_factory() as session:
        held_ceilings = await session.scalar(
            sa.text("SELECT sum(ceiling_usd) FROM funder_attempt_bindings WHERE subject_key = :subject_key"),
            {"subject_key": fence.subject_key},
        )
        settled_rows = await session.scalar(
            sa.text("SELECT count(*) FROM llm_usage_events WHERE usage_event_key = :key"),
            {"key": f"usage_openrouter_recorded_{suffix}"},
        )
        attempt_phase = await session.scalar(
            sa.text("SELECT phase FROM provider_attempt_evidence WHERE usage_event_key = :key"),
            {"key": f"usage_openrouter_recorded_{suffix}"},
        )
    state = await authority.read(fence)

    assert classify_agent_chat_error(exc=raised.value)["error_category"] == "charge_unknown"
    assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, exact_usd(held_ceilings), 1)
    assert settled_rows == 0
    assert attempt_phase == "unknown"


@pytest.mark.asyncio
async def test_recorded_openrouter_stream_that_stalls_before_its_receipt_stays_unknown_without_a_usage_row(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that stalls after dispatch but before the receipt is uncertain spend.

    Catches the stalled stream enqueueing a zero-cost ``success=False`` usage row
    with no attempt outcome, which the ledger rejects on every outbox retry, and
    the uncertain exposure staying ``dispatchable`` instead of ``unknown``.
    """
    from framework.budget.funder_delivery import deliver_funder_events
    from framework.budget.policy import exact_usd

    monkeypatch.setattr(litellm_service_module, "LLM_STREAM_IDLE_TIMEOUT", 0.2)
    recorded = _recorded_response("openrouter_deepseek_v4_flash_stream_tool_call.sse")
    before_receipt, marker, receipt_and_done = recorded.rpartition("data: {")
    provider_stalled = asyncio.Event()

    async def stalls_before_the_receipt() -> AsyncIterator[bytes]:
        yield before_receipt.encode()
        provider_stalled.set()
        await asyncio.sleep(5)
        yield (marker + receipt_and_done).encode()

    suffix = uuid4().hex
    with pytest.raises(litellm_service_module.StreamIdleTimeout):
        await _run_recorded_openrouter_turn(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
            body=stalls_before_the_receipt(),
            stream=True,
            suffix=suffix,
        )
    await drain_background_tasks(timeout=5.0)

    _, fence, authority = funded_processing_tenant
    database = await get_database()
    await deliver_funder_events(database.async_session_factory, authority, tenant_id=processing_tenant)
    usage_event_key = f"usage_openrouter_recorded_{suffix}"
    async with database.async_session_factory() as session:
        held_ceilings = await session.scalar(
            sa.text("SELECT sum(ceiling_usd) FROM funder_attempt_bindings WHERE subject_key = :subject_key"),
            {"subject_key": fence.subject_key},
        )
        attempt_phase = await session.scalar(
            sa.text("SELECT phase FROM provider_attempt_evidence WHERE usage_event_key = :key"),
            {"key": usage_event_key},
        )
        usage_payloads = await session.scalar(
            sa.text(
                "SELECT (SELECT count(*) FROM persistence_outbox WHERE usage_event_key = :key)"
                " + (SELECT count(*) FROM llm_usage_events WHERE usage_event_key = :key)"
            ),
            {"key": usage_event_key},
        )
    state = await authority.read(fence)

    assert provider_stalled.is_set()
    assert attempt_phase == "unknown"
    assert usage_payloads == 0
    assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, exact_usd(held_ceilings), 1)


def _xai_tts_execution_plan() -> XAITTSExecutionPlan:
    effective_at = datetime(2026, 8, 21, 12, 30, tzinfo=timezone.utc)
    rate_card = ProviderRateCard(
        rate_card_id="rate-card-xai-tts-runtime-test",
        billing_scope_id="billing-scope-provider-cost-test",
        provider="xai",
        source="xai_published_pricing",
        source_version="2026-08-21",
        currency="USD",
        effective_from=effective_at,
        entries=(
            ProviderRateEntry(
                model=XAI_TTS_MODEL,
                operation=XAI_TTS_OPERATION,
                meter=XAI_TTS_METER,
                unit="character",
                unit_size=Decimal(1_000_000),
                unit_price=Decimal("15"),
            ),
        ),
    )
    return XAITTSExecutionPlan(
        api_key="xai-tts-test-key",
        installation_id="installation-provider-cost-test",
        billing_scope_id="billing-scope-provider-cost-test",
        credential_version_id="credential-version-xai-tts-test",
        effective_at=effective_at,
        rate_card=rate_card,
    )


class _StubTTSClient:
    """One xAI TTS response, shaped exactly as the provider returns it."""

    def __init__(self, payload: dict | None, *, status_code: int = 200) -> None:
        self._payload = payload
        self._status_code = status_code

    async def post(self, *_args: object, **_kwargs: object) -> httpx.Response:
        return httpx.Response(
            status_code=self._status_code,
            json=self._payload if self._payload is not None else {"unexpected": "shape"},
            request=httpx.Request("POST", XAI_TTS_URL),
        )


async def _drain_and_read_tts_charge(conversation_id: str) -> sa.RowMapping:
    database = await get_database()
    assert await drain_outbox(limit=1) == 1
    async with database.async_session_factory() as session:
        return (
            (
                await session.execute(
                    sa.text(
                        "SELECT total_cost_usd, success, error_type, pricing_basis, metadata "
                        "FROM llm_usage_events WHERE conversation_id = :conversation_id"
                    ),
                    {"conversation_id": conversation_id},
                )
            )
            .mappings()
            .one()
        )


@pytest.mark.asyncio
async def test_xai_tts_charge_lands_in_llm_usage_events(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paid TTS segment must settle its exact character charge, not vanish.

    xAI meters `input_characters` against its own grapheme list, so the charge
    is priced from `audio_timestamps.graph_chars` rather than from the text
    AgentFlow submitted. 1000 characters at $15 per 1,000,000 is exactly
    $0.015, and it has to survive the outbox as that exact Decimal.
    """
    from framework.context.tool_context import current_auth_principal

    monkeypatch.setattr("framework.services.outbox_service.schedule_outbox_apply", lambda *_args: None)
    # Arming the dispatch attempt is the control database's concern and is
    # covered by the crash-boundary tests; this pins settlement.
    monkeypatch.setattr(xai_tts_service, "arm_provider_dispatch_accounting", AsyncMock(return_value=None))

    suffix = uuid4().hex
    conversation_id = f"conv_xai_tts_{suffix}"
    user_id = canonical_test_user_id("auth0|xai-tts-test")
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=user_id,
        title="xAI TTS charge integration test",
    )
    plan = _xai_tts_execution_plan()
    payload = {
        "audio": base64.b64encode(b"ID3-mp3-audio-bytes").decode("ascii"),
        "audio_timestamps": {"graph_chars": ["x"] * 1000},
    }

    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id="auth0|xai-tts-test", tenant_name=processing_tenant)
    )
    try:
        audio = await synthesize_xai_tts_segment(
            _StubTTSClient(payload),
            api_key=plan.api_key,
            text="a" * 900,
            voice_id="ara",
            language="en",
            tenant_id=processing_tenant,
            usage_context=LLMUsageContext(
                agent_name="MainAgent",
                conversation_id=conversation_id,
                call_id=f"call_xai_tts_{suffix}",
            ),
            execution_plan=plan,
        )
    finally:
        current_auth_principal.reset(principal_token)

    assert audio == b"ID3-mp3-audio-bytes"
    persisted = await _drain_and_read_tts_charge(conversation_id)
    assert persisted["total_cost_usd"] == Decimal("0.015")
    assert persisted["success"] is True
    assert persisted["error_type"] is None
    assert persisted["pricing_basis"]["cost_source"] == "published_rate"
    assert persisted["pricing_basis"]["rate_card_id"] == plan.rate_card.rate_card_id
    assert persisted["metadata"][XAI_TTS_METER] == 1000


@pytest.mark.asyncio
async def test_xai_tts_records_a_ceiling_when_a_billed_response_cannot_be_metered(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 200 means xAI has been paid, whether or not we can read the response.

    The ceiling is the submitted text: a grapheme cluster never spans fewer
    code points than one, so `len(text)` cannot under-count what was sent. The
    tool error still surfaces, but only after the charge is durable.
    """
    from framework.context.tool_context import current_auth_principal

    monkeypatch.setattr("framework.services.outbox_service.schedule_outbox_apply", lambda *_args: None)
    monkeypatch.setattr(xai_tts_service, "arm_provider_dispatch_accounting", AsyncMock(return_value=None))

    suffix = uuid4().hex
    conversation_id = f"conv_xai_tts_ceiling_{suffix}"
    user_id = canonical_test_user_id("auth0|xai-tts-ceiling-test")
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=user_id,
        title="xAI TTS ceiling integration test",
    )
    plan = _xai_tts_execution_plan()
    submitted_text = "b" * 800

    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id="auth0|xai-tts-ceiling-test", tenant_name=processing_tenant)
    )
    try:
        with pytest.raises(ToolError, match="omitted authoritative character metering"):
            await synthesize_xai_tts_segment(
                _StubTTSClient({"audio": "not-base64!!", "audio_timestamps": {}}),
                api_key=plan.api_key,
                text=submitted_text,
                voice_id="ara",
                language="en",
                tenant_id=processing_tenant,
                usage_context=LLMUsageContext(
                    agent_name="MainAgent",
                    conversation_id=conversation_id,
                    call_id=f"call_xai_tts_ceiling_{suffix}",
                ),
                execution_plan=plan,
            )
    finally:
        current_auth_principal.reset(principal_token)

    persisted = await _drain_and_read_tts_charge(conversation_id)
    # 800 characters at $15 per 1,000,000 characters.
    assert persisted["total_cost_usd"] == Decimal("0.012")
    assert persisted["success"] is False
    assert persisted["error_type"] == "XAITTSResponseUnreadable"
    assert persisted["pricing_basis"]["cost_source"] == "submitted_text_ceiling"
    assert persisted["metadata"][XAI_TTS_METER] == len(submitted_text)
