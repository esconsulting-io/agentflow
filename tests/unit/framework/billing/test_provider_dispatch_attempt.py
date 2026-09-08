from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from framework.billing import provider_dispatch_attempt as dispatch
from framework.billing.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.budget.context import BudgetContext, BudgetSubject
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


async def test_stale_pre_dispatch_releases_reservation_without_manufacturing_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock()
    enqueue = AsyncMock(return_value="release-outbox-id")
    monkeypatch.setattr(dispatch, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(dispatch, "enqueue_outbox_in_session", enqueue)

    payload = _dispatch_payload(phase="pre_dispatch")
    await dispatch.release_stale_provider_dispatch_attempt(payload, session=session)

    enqueue.assert_awaited_once_with(
        session,
        dispatch.HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS,
        _release_payload(),
    )
    assert "cost" not in repr(enqueue.await_args).lower()
    assert "uncertain_usage" not in payload
    assert "total_cost_usd" not in payload


async def test_stale_dispatchable_attempt_converts_to_a_flagged_ceiling_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale dispatch settles the captured price, never today's catalog or its Redis hold."""
    session = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(dispatch, "enqueue_outbox_in_session", enqueue)

    await dispatch.release_stale_provider_dispatch_attempt(
        _dispatch_payload(phase="dispatchable"),
        session=session,
    )

    usage_call, release_call = enqueue.await_args_list
    assert usage_call.args[1] == "record_llm_usage"
    recorded = LlmUsageOutboxPayload.decode(usage_call.args[2])
    assert recorded.usage_event_key == "usage-1"
    assert recorded.total_cost_usd == Decimal("0.25")
    assert recorded.price_snapshot is not None
    assert recorded.price_snapshot.ceiling_usd == Decimal("0.25")
    assert recorded.execution_charge is not None
    assert recorded.execution_charge.source == "estimated_ceiling"
    assert recorded.execution_charge.source_reference == f"attempt_price_snapshot:{recorded.price_snapshot.digest}"
    assert recorded.rate_card_id is None
    assert recorded.success is False
    assert recorded.error_type == dispatch.STALE_DISPATCH_ERROR_TYPE
    assert recorded.installation_id == "installation-primary"
    assert recorded.billing_scope_id == "scope-1"
    assert recorded.credential_version_id == "credential-1"
    # The hold is only given back once the ceiling is durably queued.
    assert release_call.args[1] == dispatch.HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS
    assert release_call.args[2] == _release_payload()


async def test_stale_responses_attempt_preserves_usage_and_pricing_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(dispatch, "enqueue_outbox_in_session", enqueue)

    await dispatch.release_stale_provider_dispatch_attempt(
        _dispatch_payload(operation="responses_api", pricing_operation="chat_completion"),
        session=session,
    )

    recorded = LlmUsageOutboxPayload.decode(enqueue.await_args_list[0].args[2])
    assert recorded.operation_name == "responses_api"
    assert recorded.price_snapshot is not None
    assert recorded.price_snapshot.operation == "chat_completion"


async def test_legacy_reservation_only_stale_attempt_keeps_its_pricing_breadcrumb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(dispatch, "enqueue_outbox_in_session", enqueue)

    await dispatch.release_stale_provider_dispatch_attempt(
        _dispatch_payload(phase="dispatchable", snapshot_ceiling=None, reservation_ceiling="1.00"),
        session=session,
    )

    recorded = LlmUsageOutboxPayload.decode(enqueue.await_args_list[0].args[2])
    assert recorded.total_cost_usd == Decimal("1.00")
    assert recorded.price_snapshot is None
    assert recorded.rate_card_id is None
    assert recorded.pricing_basis == {
        "pricing_source": "budget_reservation_ceiling",
        "cost_source": "reservation_basis",
        "operation": "chat_completion",
        "rate_card_id": "rate-card-1",
        "provider_request_id": "request-1",
        "request_digest": "a" * 64,
    }


async def test_stale_dispatchable_attempt_without_a_bound_stays_parked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no reserved capacity nothing bounds the spend; do not invent one."""
    session = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(dispatch, "enqueue_outbox_in_session", enqueue)

    with pytest.raises(
        dispatch.TerminalOutboxError,
        match="neither a price snapshot nor reserved capacity available",
    ):
        await dispatch.release_stale_provider_dispatch_attempt(
            _dispatch_payload(phase="dispatchable", snapshot_ceiling=None, reservation_ceiling=None),
            session=session,
        )

    enqueue.assert_not_awaited()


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

    result = await litellm_service.arm_provider_dispatch_accounting(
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
    release.assert_not_awaited()
    assert arm.await_args.kwargs["dispatchable"] is True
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
    # The Redis hold survives for release diagnostics; pricing uses the snapshot.
    assert evidence["reservation_ceiling_usd"] == "0.25"
    assert AttemptPriceSnapshot.from_payload(evidence["price_snapshot"]) == _price_snapshot()
    assert evidence["installation_id"]
    assert evidence["principal_type"] in {"human", "service", "system"}
    assert len(evidence["request_digest"]) == 64
    assert "sk-provider-secret" not in repr(arm.await_args)
    assert "sensitive prompt" not in repr(arm.await_args)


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
