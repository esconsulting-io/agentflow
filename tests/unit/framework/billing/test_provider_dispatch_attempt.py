from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from framework.billing import provider_dispatch_attempt as dispatch
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.llm import litellm_service

pytestmark = pytest.mark.unit


def _release_payload() -> dict:
    return {
        "usage_event_key": "usage-1",
        "provider": "openai",
        "model_name": "openai/gpt-5.4-mini",
        "reservations": [{"key": "tenant-budget", "reservation_id": "reservation-1"}],
    }


def _dispatch_payload(*, phase: str = "dispatchable", ceiling: str | None = "0.25") -> dict:
    return {
        "schema_version": dispatch.PROVIDER_DISPATCH_ATTEMPT_SCHEMA,
        "phase": phase,
        "tenant_id": "tenant-a",
        "usage_event_key": "usage-1",
        "budget_reservation_release": _release_payload(),
        "dispatch_evidence": {
            "provider": "openai",
            "model_name": "openai/gpt-5.4-mini",
            "operation": "chat_completion",
            "installation_id": "installation-primary",
            "billing_scope_id": "scope-1",
            "credential_version_id": "credential-1",
            "principal_type": "human",
            "rate_card_id": "rate-card-1",
            "reservation_ceiling_usd": ceiling,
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
    """A dispatch that outlived its process still owes the capacity it reserved."""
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
    assert recorded.execution_charge is not None
    assert recorded.execution_charge.source == "estimated_ceiling"
    assert recorded.execution_charge.source_reference == "budget_reservation:usage-1"
    assert recorded.rate_card_id is None
    assert recorded.success is False
    assert recorded.error_type == dispatch.STALE_DISPATCH_ERROR_TYPE
    assert recorded.installation_id == "installation-primary"
    assert recorded.billing_scope_id == "scope-1"
    assert recorded.credential_version_id == "credential-1"
    # The hold is only given back once the ceiling is durably queued.
    assert release_call.args[1] == dispatch.HANDLER_RELEASE_LLM_BUDGET_RESERVATIONS
    assert release_call.args[2] == _release_payload()


async def test_stale_dispatchable_attempt_without_a_bound_stays_parked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no reserved capacity nothing bounds the spend; do not invent one."""
    session = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(dispatch, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(dispatch, "enqueue_outbox_in_session", enqueue)

    with pytest.raises(dispatch.TerminalOutboxError, match="no reserved capacity"):
        await dispatch.release_stale_provider_dispatch_attempt(
            _dispatch_payload(phase="dispatchable", ceiling=None),
            session=session,
        )

    enqueue.assert_not_awaited()


async def test_dispatch_arm_delegates_live_reservation_without_releasing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt = dispatch.ProviderDispatchAttempt(outbox_id="dispatch-1", tenant_id="tenant-a")
    reservations = litellm_service._BudgetReservationBundle(
        tenant=litellm_service._BudgetReservation("tenant-budget", Decimal("0.25"), "reservation-1")
    )
    arm = AsyncMock(return_value=attempt)
    mark = AsyncMock()
    release = AsyncMock()
    monkeypatch.setattr(litellm_service, "arm_provider_dispatch_attempt", arm)
    monkeypatch.setattr(litellm_service, "mark_provider_dispatch_attempt_dispatchable", mark)
    monkeypatch.setattr(litellm_service, "_adjust_budget_counter_with_retry_or_raise", release)

    result = await litellm_service.arm_provider_dispatch_accounting(
        tenant_id="tenant-a",
        model="openai/gpt-5.4-mini",
        requested_model_name="openai/chat-latest",
        resolved_model_name="openai/gpt-5.4-mini",
        usage_event_key="usage-1",
        budget_reservations=reservations,
        provider_request_id="provider-request-1",
        request_params={
            "model": "openai/gpt-5.4-mini",
            "api_key": "sk-provider-secret",
            "messages": [{"role": "user", "content": "sensitive prompt"}],
        },
    )

    assert result is attempt
    release.assert_not_awaited()
    mark.assert_awaited_once_with(attempt)
    assert reservations.release_delegated is True
    assert arm.await_args.kwargs["budget_reservation_release"] == _release_payload()
    evidence = arm.await_args.kwargs["dispatch_evidence"]
    assert evidence["provider"] == "openai"
    assert evidence["model_name"] == "openai/gpt-5.4-mini"
    assert evidence["requested_model_name"] == "openai/chat-latest"
    assert evidence["resolved_model_name"] == "openai/gpt-5.4-mini"
    assert evidence["provider_request_id"] == "provider-request-1"
    # The reserved capacity is the only spend bound that survives a crash.
    assert evidence["reservation_ceiling_usd"] == "0.25"
    assert evidence["installation_id"]
    assert evidence["principal_type"] in {"human", "service", "system"}
    assert len(evidence["request_digest"]) == 64
    assert "sk-provider-secret" not in repr(arm.await_args)
    assert "sensitive prompt" not in repr(arm.await_args)


async def test_ambiguous_provider_failure_preserves_dispatch_evidence_and_hold_without_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt = dispatch.ProviderDispatchAttempt(outbox_id="dispatch-1", tenant_id="tenant-a")
    reservations = litellm_service._BudgetReservationBundle(
        tenant=litellm_service._BudgetReservation("tenant-budget", Decimal("0.25"), "reservation-1"),
        release_delegated=True,
    )
    cancel = AsyncMock()
    release = AsyncMock(return_value=True)
    record = AsyncMock()
    monkeypatch.setattr(litellm_service, "cancel_provider_dispatch_attempt", cancel)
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
    cancel.assert_not_awaited()
    release.assert_not_awaited()
    record.assert_not_awaited()
