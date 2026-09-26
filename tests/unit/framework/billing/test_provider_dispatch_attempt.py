from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from framework.billing import provider_dispatch_attempt as dispatch
from framework.billing.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.budget.context import BudgetContext, BudgetSubject
from framework.database.connection import get_async_session
from framework.llm import litellm_service
from framework.observability.usage_context import LLMUsageContext

pytestmark = pytest.mark.unit


def _release_payload() -> dict:
    return {
        "usage_event_key": "usage-1",
        "provider": "openai",
        "model_name": "openai/gpt-5.4-mini",
        "reservations": [{"key": "tenant-budget", "reservation_id": "reservation-1"}],
    }


def _price_snapshot(*, ceiling: str = "0.25") -> AttemptPriceSnapshot:
    return AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4-mini",
        operation="chat_completion",
        currency="USD",
        pricing_source="openai-pricing",
        source_reference="rate-card-test",
        source_version="2026-09-01",
        source_effective_at=dispatch.datetime(2026, 9, 1, tzinfo=dispatch.timezone.utc),
        source_digest="b" * 64,
        request_dimensions={"service_tier": "default", "routing_mode": "direct"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.25"),
                rate_entry_id="rate-input",
            ),
            AttemptPriceRate(
                meter="output_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("2"),
                rate_entry_id="rate-output",
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal(ceiling),
    )


def _dispatch_payload(
    *,
    phase: str = "dispatchable",
    snapshot_ceiling: str | None = "0.25",
    reservation_ceiling: str | None = "1.00",
    operation: str = "chat_completion",
    pricing_operation: str | None = None,
) -> dict:
    return {
        "schema_version": dispatch.PROVIDER_DISPATCH_ATTEMPT_SCHEMA,
        "phase": phase,
        "tenant_id": "tenant-a",
        "usage_event_key": "usage-1",
        "budget_reservation_release": _release_payload(),
        "dispatch_evidence": {
            "provider": "openai",
            "model_name": "openai/gpt-5.4-mini",
            "operation": operation,
            "pricing_operation": pricing_operation or operation,
            "installation_id": "installation-primary",
            "billing_scope_id": "scope-1",
            "credential_version_id": "credential-1",
            "principal_type": "human",
            "rate_card_id": "rate-card-1",
            "reservation_ceiling_usd": reservation_ceiling,
            "price_snapshot": _price_snapshot(ceiling=snapshot_ceiling).to_payload()
            if snapshot_ceiling is not None
            else None,
            "provider_request_id": "request-1",
            "request_digest": "a" * 64,
        },
    }


@pytest.mark.parametrize("payload_phase", ["pre_dispatch", "dispatchable"])
@pytest.mark.parametrize("durable_phase", [None, "pre_dispatch", "dispatchable", "unknown"])
async def test_stale_dispatch_never_invents_charge_or_releases_uncertain_exposure(
    monkeypatch, payload_phase, durable_phase
):
    session = AsyncMock()
    result = MagicMock()
    result.mappings.return_value.one_or_none.return_value = (
        None if durable_phase is None else {"phase": durable_phase, "enrolled": False}
    )
    session.execute.return_value = result
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(dispatch, "enqueue_outbox_in_session", enqueue)
    with pytest.raises(dispatch.TerminalOutboxError, match="uncertain exposure retained"):
        await dispatch.release_stale_provider_dispatch_attempt(_dispatch_payload(phase=payload_phase), session=session)
    enqueue.assert_not_awaited()


@pytest.mark.parametrize("phase", ["settled", "rejected"])
@pytest.mark.parametrize("enrolled", [True, False])
async def test_only_durable_legacy_terminal_outcome_authorizes_legacy_release(monkeypatch, phase, enrolled):
    session = AsyncMock()
    result = MagicMock()
    result.mappings.return_value.one_or_none.return_value = {"phase": phase, "enrolled": enrolled}
    session.execute.return_value = result
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(dispatch, "enqueue_outbox_in_session", enqueue)
    await dispatch.release_stale_provider_dispatch_attempt(_dispatch_payload(), session=session)
    if enrolled:
        enqueue.assert_not_awaited()
    else:
        enqueue.assert_awaited_once_with(session, dispatch.HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS, _release_payload())


async def test_dispatch_arm_delegates_live_reservation_without_releasing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt = dispatch.ProviderDispatchAttempt(attempt_id="dispatch-1", tenant_id="tenant-a", usage_event_key="usage-1")
    reservations = litellm_service._BudgetReservationBundle(
        tenant=litellm_service._BudgetReservation("tenant-budget", Decimal("0.25"), "reservation-1")
    )
    arm = AsyncMock(return_value=attempt)
    release = AsyncMock()
    monkeypatch.setattr(litellm_service, "arm_provider_dispatch_attempt", arm)
    monkeypatch.setattr(litellm_service, "_adjust_budget_counter_with_retry_or_raise", release)
    fence, authority = object(), object()
    admit = AsyncMock(return_value=True)
    monkeypatch.setattr("framework.budget.funder_runtime.runtime_authority", lambda: authority)
    monkeypatch.setattr("framework.budget.funder_runtime.load_runtime_fence", AsyncMock(return_value=fence))
    monkeypatch.setattr("framework.budget.funder_admission.admit_prepared_attempt", admit)
    monkeypatch.setattr(litellm_service._litellm_any, "token_counter", lambda **_kwargs: 100)

    from tests.component.llm.test_litellm_service_core import _local_charge_plan

    result = await litellm_service.arm_provider_dispatch_accounting(
        charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
        tenant_id="tenant-a",
        model="openai/gpt-5.4-mini",
        requested_model_name="openai/chat-latest",
        resolved_model_name="openai/gpt-5.4-mini",
        usage_event_key="usage-1",
        budget_reservations=reservations,
        price_snapshot=_price_snapshot(),
        provider_request_id="provider-request-1",
        request_params={
            "model": "openai/gpt-5.4-mini",
            "api_key": "sk-provider-secret",
            "messages": [{"role": "user", "content": "sensitive prompt"}],
            "max_tokens": 100,
        },
        context=LLMUsageContext(
            budget_context=BudgetContext(
                provider="xplor",
                funder_subject=BudgetSubject(provider="xplor", subject_type="hq_pool", subject_id="hq-a"),
                attribution_subject=BudgetSubject(provider="xplor", subject_type="account", subject_id="account-a"),
            )
        ),
    )

    assert result is attempt
    admit.assert_awaited_once_with(get_async_session, authority, attempt, fence, enforce=False)
    release.assert_not_awaited()
    assert arm.await_args.kwargs["dispatchable"] is False
    admit.assert_awaited_once()
    assert admit.await_args.args[1:] == (authority, attempt, fence)
    assert reservations.release_delegated is True
    assert arm.await_args.kwargs["budget_reservation_release"] == _release_payload()
    evidence = arm.await_args.kwargs["dispatch_evidence"]
    assert evidence["funding"]["tenant_id"] == "tenant-a"
    assert evidence["funding"]["context"]["funderSubject"]["subjectId"] == "hq-a"
    assert evidence["funding"]["context"]["attributionSubject"]["subjectId"] == "account-a"
    assert evidence["provider"] == "openai"
    assert evidence["model_name"] == "openai/gpt-5.4-mini"
    assert evidence["requested_model_name"] == "openai/chat-latest"
    assert evidence["resolved_model_name"] == "openai/gpt-5.4-mini"
    assert evidence["provider_request_id"] == "provider-request-1"
    # Legacy release evidence survives; the new hold is priced from this request.
    assert Decimal(evidence["reservation_ceiling_usd"]) == Decimal("0.000225")
    retained_price = AttemptPriceSnapshot.from_payload(evidence["price_snapshot"])
    assert retained_price.rates == _price_snapshot().rates
    assert retained_price.ceiling_usd == Decimal("0.000225")
    assert evidence["installation_id"] is None
    assert evidence["principal_type"] in {"human", "service", "system"}
    assert len(evidence["request_digest"]) == 64
    assert "sk-provider-secret" not in repr(arm.await_args)
    assert "sensitive prompt" not in repr(arm.await_args)


@pytest.mark.parametrize("model", ["xai/grok-4.3", "xai/grok-4.20-0309-non-reasoning"])
async def test_xai_responses_dispatch_captures_request_sized_admission_price(
    monkeypatch: pytest.MonkeyPatch, model: str
):
    from datetime import datetime, timezone

    from framework.llm.litellm_service import ProviderChargePlan

    attempt = dispatch.ProviderDispatchAttempt(attempt_id="dispatch-xai", tenant_id="tenant-a", usage_event_key="xai-1")
    charge_plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="scope-test",
        credential_version_id="credential-test",
        provider="xai",
        operation="chat_completion",
        effective_at=datetime(2026, 9, 24, tzinfo=timezone.utc),
        request_dimensions={"service_tier": "default"},
        rate_card=None,
    )
    arm = AsyncMock(return_value=attempt)
    admit = AsyncMock(return_value=True)
    fence, authority = object(), object()
    monkeypatch.setattr(litellm_service, "arm_provider_dispatch_attempt", arm)
    monkeypatch.setattr(litellm_service._litellm_any, "token_counter", lambda **_kwargs: 100)
    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr("framework.budget.funder_runtime.runtime_authority", lambda: authority)
    monkeypatch.setattr("framework.budget.funder_runtime.load_runtime_fence", AsyncMock(return_value=fence))
    monkeypatch.setattr("framework.budget.funder_admission.admit_prepared_attempt", admit)

    result = await litellm_service.arm_provider_dispatch_accounting(
        tenant_id="tenant-a",
        model=model,
        operation="responses_api",
        usage_event_key="xai-1",
        budget_reservations=None,
        charge_plan=charge_plan,
        request_params={
            "model": model,
            "messages": [{"role": "user", "content": "Answer 2 + 2."}],
            "tools": [],
            "max_output_tokens": 64,
        },
        context=LLMUsageContext(
            budget_context=BudgetContext(
                provider="xplor",
                funder_subject=BudgetSubject(provider="xplor", subject_type="hq_pool", subject_id="hq-a"),
            )
        ),
    )

    assert result is attempt
    admit.assert_awaited_once()
    evidence = arm.await_args.kwargs["dispatch_evidence"]
    assert evidence["operation"] == "responses_api"
    assert evidence["pricing_operation"] == "chat_completion"
    assert evidence["reservation_estimate"] == {"input_tokens": 100, "output_tokens": 64}
    snapshot = AttemptPriceSnapshot.from_payload(evidence["price_snapshot"])
    assert snapshot.provider == "xai"
    assert snapshot.model_name == model
    assert snapshot.operation == "chat_completion"
    assert snapshot.source_reference.startswith("code-catalog:")
    assert snapshot.ceiling_usd > 0


async def test_ambiguous_provider_failure_preserves_dispatch_evidence_and_hold_without_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt = dispatch.ProviderDispatchAttempt(attempt_id="dispatch-1", tenant_id="tenant-a", usage_event_key="usage-1")
    reservations = litellm_service._BudgetReservationBundle(
        tenant=litellm_service._BudgetReservation("tenant-budget", Decimal("0.25"), "reservation-1"),
        release_delegated=True,
    )
    unknown = AsyncMock()
    release = AsyncMock(return_value=True)
    record = AsyncMock()
    monkeypatch.setattr(litellm_service, "record_provider_dispatch_unknown", unknown)
    monkeypatch.setattr(litellm_service, "_release_budget_reservation_bundle", release)
    monkeypatch.setattr(litellm_service, "_record_llm_usage_event", record)

    recorded = await litellm_service.record_provider_attempt_failure(
        tenant_id="tenant-a",
        context=None,
        model="openai/gpt-5.4-mini",
        operation="chat_completion",
        usage_event_key="usage-1",
        budget_reservations=reservations,
        provider_dispatch_attempt=attempt,
        provider_started=True,
        duration_ms=12,
        error_type="TimeoutError",
    )

    assert recorded is False
    unknown.assert_awaited_once_with(attempt, reason="TimeoutError")
    release.assert_not_awaited()
    record.assert_not_awaited()


async def test_exact_charge_above_snapshot_ceiling_is_recorded_with_breach_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Known provider spend wins over a pre-dispatch ceiling that proved too low."""
    snapshot = _price_snapshot(ceiling="0.25")
    attempt = dispatch.ProviderDispatchAttempt(
        attempt_id="dispatch-1",
        tenant_id="tenant-a",
        usage_event_key="usage-1",
        price_snapshot=snapshot,
    )
    line = litellm_service.BillableLineItem(
        meter="input_tokens",
        quantity=Decimal("2000000"),
        unit="token",
        unit_size=Decimal("1000000"),
        unit_price=Decimal("0.25"),
        amount=Decimal("0.5"),
        rate_entry_id="rate-input",
    )
    charge = litellm_service.ExecutionCharge(
        source="rate_card",
        source_reference="rate-card-test",
        lines=(line,),
        total=Decimal("0.5"),
    )
    enqueue = AsyncMock(return_value=True)
    log_error = Mock()
    monkeypatch.setattr(litellm_service, "_enqueue_llm_usage_event_payload", enqueue)
    monkeypatch.setattr(litellm_service.logger, "error", log_error)

    assert await litellm_service.record_llm_usage_event(
        tenant_id="tenant-a",
        context=None,
        model="openai/gpt-5.4-mini",
        input_tokens=2_000_000,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        input_cost_usd=Decimal("0.5"),
        total_cost_usd=Decimal("0.5"),
        pricing_version="test-pricing-v1",
        pricing_basis={"pricing_source": "test"},
        usage_event_key="usage-1",
        success=True,
        provider_dispatch_attempt=attempt,
        execution_charge=charge,
        installation_id="installation-primary",
        billing_scope_id="scope-1",
        credential_version_id="credential-1",
        billing_provider="openai",
        served_model_name="openai/gpt-5.4-mini",
    )

    queued = LlmUsageOutboxPayload.decode(enqueue.await_args.kwargs["payload"])
    assert queued.execution_charge == charge
    assert queued.price_snapshot == snapshot
    assert queued.total_cost_usd == Decimal("0.5")
    assert queued.pricing_basis == {
        "pricing_source": "test",
        "price_snapshot_ceiling_breached": True,
        "price_snapshot_ceiling_usd": "0.25",
        "price_snapshot_actual_usd": "0.5",
        "price_snapshot_ceiling_overage_usd": "0.25",
    }
    assert enqueue.await_args.kwargs["provider_dispatch_attempt"] == attempt
    assert log_error.call_args.kwargs["event"] == "llm.cost_accounting.price_snapshot_ceiling_breached"
