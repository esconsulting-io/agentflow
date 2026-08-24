"""Disposable PostgreSQL coverage for exact provider-reported cost persistence."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.billing.pricing import apply_provider_reported_total_cost
from framework.billing.provider_dispatch_attempt import (
    arm_provider_dispatch_attempt,
    cancel_provider_dispatch_attempt,
    mark_provider_dispatch_attempt_dispatchable,
    prepare_provider_dispatch_finalization_in_session,
)
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from framework.control_database import close_control_database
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
    HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS,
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
OPENROUTER_MODEL = "openrouter/poolside/laguna-s-2.1"
TEST_REDIS_URL = "redis://127.0.0.1:6379/15"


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
    await close_control_database()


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
) -> None:
    """Configure the disposable tenant exactly as the real platform request path expects."""
    from framework.billing import budget_reservation_release

    await get_tenant_llm_service().set_model_availability(
        tenant_id,
        disabled_providers=[],
        enabled_models=[OPENROUTER_MODEL],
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
                        "cached_cost_usd, cache_write_cost_usd, total_cost_usd, pricing_basis, metadata "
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
        release_payload = (
            (
                await session.execute(
                    sa.text(
                        "SELECT payload FROM persistence_outbox "
                        "WHERE handler = :handler AND payload ->> 'usage_event_key' = :usage_event_key"
                    ),
                    {
                        "handler": HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS,
                        "usage_event_key": usage_event_key,
                    },
                )
            )
            .mappings()
            .one()
        )["payload"]

    outbox_payload = outbox_row["payload"]
    assert outbox_row["usage_total_cost_usd"] == expected_cost
    assert Decimal(outbox_payload["total_cost_usd"]) == expected_cost
    assert outbox_payload["pricing_basis"]["cost_source"] == "provider_reported_total"
    assert outbox_payload["pricing_basis"]["provider_reported_cost_source"] == "usage.cost"
    assert outbox_payload["charge_source"] == "provider_receipt"
    assert outbox_payload["charge_source_reference"] == expected_source_reference
    assert outbox_payload["installation_id"]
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
    assert usage_row["pricing_basis"] == outbox_payload["pricing_basis"]
    assert usage_row["metadata"]["stream"] is expected_stream
    assert usage_row["metadata"]["reasoning_effort"] is None
    assert usage_row["input_cost_usd"] == 0
    assert usage_row["output_cost_usd"] == 0
    assert usage_row["cached_cost_usd"] == 0
    assert usage_row["cache_write_cost_usd"] == 0
    assert conversation_total == expected_cost
    assert pending_count == 0

    # Exact accounting is not complete until the separately durable release
    # intent has run. Prove both the tenant and user reservations are released
    # instead of leaving capacity stranded until their TTLs expire.
    assert await drain_outbox(limit=1) == 1
    import redis.asyncio as aioredis

    redis_client = aioredis.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        for reservation in release_payload["reservations"]:
            assert await redis_client.get(reservation["key"]) is None
            assert await redis_client.get(f"{reservation['key']}:lease:{reservation['reservation_id']}") == "released"
    finally:
        await redis_client.aclose()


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
                sa.text("SELECT payload ->> 'phase' FROM persistence_outbox WHERE id = :id"),
                {"id": attempt.outbox_id},
            )

    assert await phase() == "pre_dispatch"
    await mark_provider_dispatch_attempt_dispatchable(attempt)
    assert await phase() == "dispatchable"

    # A normal pre-dispatch cancellation cannot erase an attempt after the
    # provider boundary is armed; only an explicit ambiguous-outcome cleanup can.
    await cancel_provider_dispatch_attempt(attempt)
    assert await phase() == "dispatchable"
    await cancel_provider_dispatch_attempt(attempt, any_phase=True)
    assert await phase() is None

    finalized = await arm_provider_dispatch_attempt(
        tenant_id=processing_tenant,
        usage_event_key=f"{usage_event_key}:finalized",
        budget_reservation_release=None,
        dispatch_evidence=dispatch_evidence,
    )
    assert finalized is not None
    await mark_provider_dispatch_attempt_dispatchable(finalized)
    async with database.async_session_factory() as session:
        await prepare_provider_dispatch_finalization_in_session(session, finalized)
        await session.commit()
    async with database.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM persistence_outbox WHERE id = :id"),
                {"id": finalized.outbox_id},
            )
            == 0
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


@pytest.mark.asyncio
async def test_non_stream_chat_completion_persists_exact_provider_receipt_end_to_end(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The standard non-stream path must carry the provider receipt through every durable layer."""
    from framework.context.tool_context import current_auth_principal

    suffix = uuid4().hex
    conversation_id = f"conv_openrouter_non_stream_{suffix}"
    usage_event_key = f"usage_openrouter_non_stream_{suffix}"
    user_id = "auth0|provider-non-stream-test"
    exact_cost = PROVIDER_REPORTED_COST
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=canonical_test_user_id(user_id),
        title="OpenRouter non-stream accounting integration test",
    )
    await _install_usage_outbox_delete_audit()
    await _prepare_real_runtime_governance(
        tenant_id=processing_tenant,
        updated_by=user_id,
        monkeypatch=monkeypatch,
    )

    response = SimpleNamespace(
        id=f"generation-non-stream-{suffix}",
        model="poolside/laguna-s-2.1",
        choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=None))],
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            prompt_tokens_details=SimpleNamespace(cached_tokens=10, cache_creation_tokens=5),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=4),
            cost=str(exact_cost),
        ),
        _hidden_params={},
    )
    provider_response = AsyncMock(return_value=response)
    monkeypatch.setattr(litellm_service_module.litellm, "acompletion", provider_response)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    context = SimpleNamespace(
        conversation_id=conversation_id,
        call_id=f"call_openrouter_non_stream_{suffix}",
        agent_id="agent_provider_non_stream_test",
        agent_name="MainAgent",
    )
    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id=user_id, tenant_name=processing_tenant)
    )
    try:
        result = await _runtime_service().create_chat_completion(
            messages=[{"role": "user", "content": "Return one word."}],
            model=OPENROUTER_MODEL,
            temperature=0.7,
            stream=False,
            tenant_id=processing_tenant,
            context=context,
            usage_event_key=usage_event_key,
        )
    finally:
        current_auth_principal.reset(principal_token)

    assert result is response
    provider_response.assert_awaited_once()
    assert provider_response.await_args.kwargs["model"] == OPENROUTER_MODEL
    assert provider_response.await_args.kwargs["stream"] is False
    await _assert_runtime_cost_persisted(
        conversation_id=conversation_id,
        usage_event_key=usage_event_key,
        expected_cost=exact_cost,
        expected_input_tokens=100,
        expected_output_tokens=20,
        expected_cached_tokens=10,
        expected_cache_write_tokens=5,
        expected_reasoning_tokens=4,
        expected_stream=False,
        expected_source_reference=f"generation-non-stream-{suffix}",
    )


@pytest.mark.asyncio
async def test_streaming_chat_completion_persists_exact_provider_receipt_end_to_end(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fully consumed standard stream must persist its terminal provider receipt exactly."""
    from framework.context.tool_context import current_auth_principal

    suffix = uuid4().hex
    conversation_id = f"conv_openrouter_stream_{suffix}"
    usage_event_key = f"usage_openrouter_stream_{suffix}"
    user_id = "auth0|provider-stream-test"
    exact_cost = Decimal("0.2345678912345678912345678912")
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=canonical_test_user_id(user_id),
        title="OpenRouter streaming accounting integration test",
    )
    await _install_usage_outbox_delete_audit()
    await _prepare_real_runtime_governance(
        tenant_id=processing_tenant,
        updated_by=user_id,
        monkeypatch=monkeypatch,
    )

    async def provider_stream():
        yield SimpleNamespace(
            id=f"generation-stream-{suffix}",
            model="poolside/laguna-s-2.1",
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="done", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        )
        yield SimpleNamespace(
            id=f"generation-stream-{suffix}",
            model="poolside/laguna-s-2.1",
            choices=[],
            usage=SimpleNamespace(
                prompt_tokens=150,
                completion_tokens=30,
                prompt_tokens_details=SimpleNamespace(cached_tokens=25, cache_creation_tokens=10),
                completion_tokens_details=SimpleNamespace(reasoning_tokens=6),
                cost=str(exact_cost),
            ),
        )

    provider_response = AsyncMock(return_value=provider_stream())
    monkeypatch.setattr(litellm_service_module.litellm, "acompletion", provider_response)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    context = SimpleNamespace(
        conversation_id=conversation_id,
        call_id=f"call_openrouter_stream_{suffix}",
        agent_id="agent_provider_stream_test",
        agent_name="MainAgent",
    )
    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id=user_id, tenant_name=processing_tenant)
    )
    try:
        stream = await _runtime_service().create_chat_completion(
            messages=[{"role": "user", "content": "Return one word."}],
            model=OPENROUTER_MODEL,
            temperature=0.7,
            stream=True,
            tenant_id=processing_tenant,
            context=context,
            usage_event_key=usage_event_key,
        )
        chunks = [chunk async for chunk in stream]
    finally:
        current_auth_principal.reset(principal_token)

    assert len(chunks) == 2
    provider_response.assert_awaited_once()
    assert provider_response.await_args.kwargs["model"] == OPENROUTER_MODEL
    assert provider_response.await_args.kwargs["stream"] is True
    assert provider_response.await_args.kwargs["stream_options"] == {"include_usage": True}
    await _assert_runtime_cost_persisted(
        conversation_id=conversation_id,
        usage_event_key=usage_event_key,
        expected_cost=exact_cost,
        expected_input_tokens=150,
        expected_output_tokens=30,
        expected_cached_tokens=25,
        expected_cache_write_tokens=10,
        expected_reasoning_tokens=6,
        expected_stream=True,
        expected_source_reference=f"generation-stream-{suffix}",
    )


@pytest.mark.asyncio
async def test_closing_openrouter_stream_drains_terminal_receipt_before_persisting_charge(
    processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A downstream close after visible output must still settle OpenRouter's final receipt."""
    from framework.context.tool_context import current_auth_principal

    suffix = uuid4().hex
    conversation_id = f"conv_openrouter_cancel_{suffix}"
    usage_event_key = f"usage_openrouter_cancel_{suffix}"
    user_id = "auth0|provider-cancel-test"
    exact_cost = Decimal("0.3456789123456789123456789123")
    terminal_receipt_reached = asyncio.Event()
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=canonical_test_user_id(user_id),
        title="OpenRouter cancellation accounting integration test",
    )
    await _install_usage_outbox_delete_audit()
    await _prepare_real_runtime_governance(
        tenant_id=processing_tenant,
        updated_by=user_id,
        monkeypatch=monkeypatch,
    )

    async def provider_stream():
        yield SimpleNamespace(
            id=f"generation-cancel-{suffix}",
            model="poolside/laguna-s-2.1",
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="visible", reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        )
        terminal_receipt_reached.set()
        yield SimpleNamespace(
            id=f"generation-cancel-{suffix}",
            model="poolside/laguna-s-2.1",
            choices=[],
            usage=SimpleNamespace(
                prompt_tokens=80,
                completion_tokens=12,
                prompt_tokens_details=SimpleNamespace(cached_tokens=5, cache_creation_tokens=0),
                completion_tokens_details=SimpleNamespace(reasoning_tokens=2),
                cost=str(exact_cost),
            ),
        )

    monkeypatch.setattr(
        litellm_service_module.litellm,
        "acompletion",
        AsyncMock(return_value=provider_stream()),
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    context = SimpleNamespace(
        conversation_id=conversation_id,
        call_id=f"call_openrouter_cancel_{suffix}",
        agent_id="agent_provider_cancel_test",
        agent_name="MainAgent",
    )
    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id=user_id, tenant_name=processing_tenant)
    )
    try:
        stream = await _runtime_service().create_chat_completion(
            messages=[{"role": "user", "content": "Return one word."}],
            model=OPENROUTER_MODEL,
            temperature=0.7,
            stream=True,
            tenant_id=processing_tenant,
            context=context,
            usage_event_key=usage_event_key,
        )
        first_chunk = await stream.__anext__()
        await stream.aclose()
    finally:
        current_auth_principal.reset(principal_token)

    assert first_chunk.choices[0].delta.content == "visible"
    assert terminal_receipt_reached.is_set()
    await _assert_runtime_cost_persisted(
        conversation_id=conversation_id,
        usage_event_key=usage_event_key,
        expected_cost=exact_cost,
        expected_input_tokens=80,
        expected_output_tokens=12,
        expected_cached_tokens=5,
        expected_cache_write_tokens=0,
        expected_reasoning_tokens=2,
        expected_stream=True,
        expected_source_reference=f"generation-cancel-{suffix}",
    )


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
