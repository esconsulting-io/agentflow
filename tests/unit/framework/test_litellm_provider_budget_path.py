from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
import uuid

import pytest

from framework.budget.attempts import BudgetSettlementOutcome
from framework.budget.context import budget_context_scope
from framework.budget.providers import tenant_budget_context
from framework.llm import litellm_service

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


async def test_governance_skips_legacy_month_scan_for_trusted_budget_context(monkeypatch) -> None:
    context = SimpleNamespace(budget_context=tenant_budget_context("tenant-a"))
    old_gate = AsyncMock()
    rate_gate = AsyncMock()
    monkeypatch.setattr(litellm_service, "check_and_reserve_tenant_capacity", old_gate)
    monkeypatch.setattr(litellm_service, "_check_llm_rate_limit_for_user", rate_gate)
    monkeypatch.setattr(
        litellm_service,
        "resolve_tenant_litellm_credentials",
        AsyncMock(return_value=SimpleNamespace(params={})),
    )
    monkeypatch.setattr(litellm_service, "cached_tenant_litellm_credentials", Mock(return_value=None))
    monkeypatch.setattr(litellm_service, "store_tenant_litellm_credentials", Mock())

    governed = await litellm_service._resolve_litellm_credentials_with_governance(
        "tenant-a",
        context=context,
        target_model="openai/gpt-5.4-mini",
    )

    old_gate.assert_not_awaited()
    rate_gate.assert_awaited_once()
    assert governed.budget_reservations.has_reservations is False


async def test_provider_attempt_prepares_all_dimensions_before_dispatch(monkeypatch) -> None:
    context = SimpleNamespace(
        budget_context=tenant_budget_context("tenant-a"),
        agent_id="agent-1",
    )
    admitted = SimpleNamespace()
    manager = SimpleNamespace(prepare_for_provider=AsyncMock(return_value=admitted))
    database = SimpleNamespace(async_session_factory=Mock())
    monkeypatch.setattr(litellm_service, "_litellm_token_counter", Mock(side_effect=[20, 5]))
    monkeypatch.setattr(
        litellm_service,
        "maximum_provider_attempt_cost_usd",
        Mock(return_value=Decimal("1.25000000")),
    )
    monkeypatch.setattr(litellm_service, "_require_budget_redis", Mock(return_value=object()))
    monkeypatch.setattr(litellm_service, "ProviderAttemptBudgetManager", Mock(return_value=manager))
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=database),
    )

    result = await litellm_service._prepare_provider_budget_attempt(
        tenant_id="tenant-a",
        context=context,
        event_key="usage-attempt-1",
        requested_model="chat-latest",
        resolved_model="openai/gpt-5.4-mini",
        messages=[{"role": "user", "content": "hello"}],
        tools=[{"type": "function", "function": {"name": "search"}}],
        max_output_tokens=100,
        operation="chat_completion",
        service_tier="priority",
        pricing_version="pricing-v1",
    )

    assert result is not None
    assert result.admitted is admitted
    prepare = manager.prepare_for_provider.await_args.kwargs
    assert prepare["event_key"] == "usage-attempt-1"
    assert prepare["reservation_usd"] == Decimal("1.25000000")
    assert prepare["attempt_dimensions"].requested_model == "chat-latest"
    assert prepare["attempt_dimensions"].operation == "chat_completion"


async def test_provider_attempts_reuse_one_tenant_manager_for_batching(monkeypatch) -> None:
    context = SimpleNamespace(budget_context=tenant_budget_context("tenant-a"))
    manager = SimpleNamespace(prepare_for_provider=AsyncMock(side_effect=[SimpleNamespace(), SimpleNamespace()]))
    manager_factory = Mock(return_value=manager)
    database = SimpleNamespace(async_session_factory=Mock())
    redis_client = object()
    monkeypatch.setattr(litellm_service, "_require_budget_redis", Mock(return_value=redis_client))
    monkeypatch.setattr(litellm_service, "ProviderAttemptBudgetManager", manager_factory)
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=database),
    )

    for index in range(2):
        await litellm_service.prepare_provider_budget_attempt_with_reservation(
            tenant_id="tenant-a",
            context=context,
            event_key=f"usage-attempt-{index}",
            requested_model="openai/gpt-5.4-mini",
            resolved_model="openai/gpt-5.4-mini",
            reservation_usd=Decimal("0.50000000"),
            operation="chat_completion",
            service_tier=None,
            pricing_version="pricing-v1",
        )

    manager_factory.assert_called_once()
    assert manager.prepare_for_provider.await_count == 2


async def test_provider_attempt_uses_server_bound_ambient_context_for_tool_calls(monkeypatch) -> None:
    admitted = SimpleNamespace()
    manager = SimpleNamespace(prepare_for_provider=AsyncMock(return_value=admitted))
    monkeypatch.setattr(litellm_service, "_litellm_token_counter", Mock(return_value=20))
    monkeypatch.setattr(
        litellm_service,
        "maximum_provider_attempt_cost_usd",
        Mock(return_value=Decimal("0.50000000")),
    )
    monkeypatch.setattr(litellm_service, "_require_budget_redis", Mock(return_value=object()))
    monkeypatch.setattr(litellm_service, "ProviderAttemptBudgetManager", Mock(return_value=manager))
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=Mock())),
    )

    with budget_context_scope(tenant_budget_context("tenant-a")):
        result = await litellm_service._prepare_provider_budget_attempt(
            tenant_id="tenant-a",
            context=None,
            event_key="tool-attempt-1",
            requested_model="openai/gpt-5.4-mini",
            resolved_model="openai/gpt-5.4-mini",
            messages=[{"role": "user", "content": "hello"}],
            tools=None,
            max_output_tokens=100,
            operation="chat_completion",
            service_tier=None,
            pricing_version="pricing-v1",
        )

    assert result is not None
    assert manager.prepare_for_provider.await_args.kwargs["budget_context"] == tenant_budget_context("tenant-a")


async def test_provider_attempt_without_trusted_context_fails_closed() -> None:
    with pytest.raises(litellm_service.BudgetEnforcementUnavailable, match="trusted budget context"):
        await litellm_service.prepare_provider_budget_attempt_with_reservation(
            tenant_id="tenant-a",
            context=None,
            event_key="missing-context-attempt",
            requested_model="openai/gpt-5.4-mini",
            resolved_model="openai/gpt-5.4-mini",
            reservation_usd=Decimal("0.50000000"),
            operation="system_maintenance",
            service_tier=None,
            pricing_version="pricing-v1",
        )


async def test_provider_attempt_without_tenant_identity_fails_closed() -> None:
    with pytest.raises(litellm_service.BudgetEnforcementUnavailable, match="trusted tenant identity"):
        await litellm_service.prepare_provider_budget_attempt_with_reservation(
            tenant_id=None,
            context=SimpleNamespace(budget_context=tenant_budget_context("tenant-a")),
            event_key="missing-tenant-attempt",
            requested_model="openai/gpt-5.4-mini",
            resolved_model="openai/gpt-5.4-mini",
            reservation_usd=Decimal("0.50000000"),
            operation="system_maintenance",
            service_tier=None,
            pricing_version="pricing-v1",
        )


async def test_usage_recording_delegates_success_and_uncertainty_to_attempt_manager(monkeypatch) -> None:
    admitted = SimpleNamespace(plan=SimpleNamespace(operation_id=uuid.uuid4()))
    manager = SimpleNamespace(
        settle=AsyncMock(return_value=BudgetSettlementOutcome(True, True)),
        record_provider_rejected_no_spend=AsyncMock(return_value=True),
        record_uncertain_outcome=AsyncMock(return_value=True),
    )
    attempt = litellm_service._ProviderBudgetAttempt(manager=manager, admitted=admitted)
    enqueue = AsyncMock()
    monkeypatch.setattr(litellm_service, "enqueue_outbox", enqueue)

    common = {
        "tenant_id": "tenant-a",
        "context": None,
        "model": "openai/gpt-5.4-mini",
        "input_tokens": 10,
        "output_tokens": 2,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "usage_event_key": "usage-attempt-1",
        "provider_budget_attempt": attempt,
    }
    assert await litellm_service.record_llm_usage_event(
        **common,
        total_cost_usd=0.25,
        success=True,
    )
    assert await litellm_service.record_llm_usage_event(
        **{**common, "usage_event_key": "usage-attempt-2"},
        success=False,
        error_type="TimeoutError",
    )
    assert await litellm_service.record_llm_usage_event(
        **{**common, "usage_event_key": "usage-attempt-3"},
        success=False,
        error_type="AuthenticationError",
    )

    manager.settle.assert_awaited_once()
    manager.record_uncertain_outcome.assert_awaited_once()
    manager.record_provider_rejected_no_spend.assert_awaited_once()
    enqueue.assert_not_awaited()


async def test_provider_start_failure_aborts_before_network_dispatch() -> None:
    admitted = SimpleNamespace()
    manager = SimpleNamespace(
        mark_provider_started=AsyncMock(side_effect=RuntimeError("database unavailable")),
        abort_before_provider=AsyncMock(),
    )
    attempt = litellm_service._ProviderBudgetAttempt(manager=manager, admitted=admitted)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await litellm_service._mark_provider_budget_attempt_started(attempt)

    manager.abort_before_provider.assert_awaited_once_with(admitted)


async def test_responses_nonstream_owns_one_budgeted_provider_attempt() -> None:
    service = litellm_service.LiteLLMService.__new__(litellm_service.LiteLLMService)
    service.default_model = "openai/gpt-5.4"
    service.request_timeout = 60
    service.enable_token_counting = True
    service.enable_cost_tracking = True
    service.enable_overhead_monitoring = False
    service._tenant_llm_service = None
    service._llm_semaphore = asyncio.BoundedSemaphore(1)

    context = SimpleNamespace(budget_context=tenant_budget_context("tenant-a"))
    provider_attempt = SimpleNamespace()
    prepare = AsyncMock(return_value=provider_attempt)
    mark_started = AsyncMock()
    record_usage = AsyncMock(return_value=True)
    provider_call = AsyncMock(return_value=SimpleNamespace(id="resp-1", output=[], usage=None))
    governed = SimpleNamespace(
        credentials=SimpleNamespace(params={}),
        budget_reservations=litellm_service._BudgetReservationBundle(),
    )

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch(
            "framework.llm.litellm_service._resolve_litellm_credentials_with_governance",
            new=AsyncMock(return_value=governed),
        ),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.annotation_context", return_value=contextlib.nullcontext()),
        patch(
            "framework.llm.litellm_service.start_llm_span",
            return_value=MagicMock(span=MagicMock()),
        ),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.start_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()),
        patch("framework.llm.litellm_service._assert_responses_nonstream_output_contract"),
        patch("framework.llm.litellm_service._install_shared_http_client_for_request", return_value=object()),
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=prepare),
        patch("framework.llm.litellm_service._mark_provider_budget_attempt_started", new=mark_started),
        patch("framework.llm.litellm_service._record_llm_usage_event", new=record_usage),
        patch("framework.llm.litellm_service._litellm_any.aresponses", new=provider_call),
    ):
        await service.create_response(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            max_tokens=64,
            stream=False,
            context=context,
            tenant_id="tenant-a",
        )

    prepare.assert_awaited_once()
    mark_started.assert_awaited_once_with(provider_attempt)
    assert provider_call.await_args.kwargs["num_retries"] == 0
    assert record_usage.await_args.kwargs["provider_budget_attempt"] is provider_attempt


async def test_responses_stream_retry_uses_distinct_budgeted_attempts() -> None:
    service = litellm_service.LiteLLMService.__new__(litellm_service.LiteLLMService)
    service.default_model = "openai/gpt-5.4"
    service.request_timeout = 60
    service.enable_token_counting = True
    service.enable_cost_tracking = True
    service.enable_overhead_monitoring = False
    service._tenant_llm_service = None
    service._llm_semaphore = asyncio.BoundedSemaphore(1)

    class FakeStream:
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.closed = True

    async def retry_once(opener, **_kwargs):
        with pytest.raises(RuntimeError, match="transient"):
            await opener()
        return await opener()

    context = SimpleNamespace(budget_context=tenant_budget_context("tenant-a"))
    first_attempt = SimpleNamespace(name="first")
    second_attempt = SimpleNamespace(name="second")
    prepare = AsyncMock(side_effect=[first_attempt, second_attempt])
    mark_started = AsyncMock()
    record_usage = AsyncMock(return_value=True)
    raw_stream = FakeStream()
    provider_call = AsyncMock(side_effect=[RuntimeError("transient"), raw_stream])
    governed = SimpleNamespace(
        credentials=SimpleNamespace(params={}),
        budget_reservations=litellm_service._BudgetReservationBundle(),
    )

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch(
            "framework.llm.litellm_service._resolve_litellm_credentials_with_governance",
            new=AsyncMock(return_value=governed),
        ),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.annotation_context", return_value=contextlib.nullcontext()),
        patch(
            "framework.llm.litellm_service.start_llm_span",
            return_value=MagicMock(span=MagicMock()),
        ),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.start_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()),
        patch("framework.llm.litellm_service._install_shared_http_client_for_request", return_value=object()),
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=prepare),
        patch("framework.llm.litellm_service._mark_provider_budget_attempt_started", new=mark_started),
        patch("framework.llm.litellm_service._record_llm_usage_event", new=record_usage),
        patch("framework.llm.litellm_service._prime_async_stream", new=AsyncMock(return_value=raw_stream)),
        patch("framework.llm.litellm_service._litellm_any.aresponses", new=provider_call),
        patch.object(service, "_open_stream_with_retry", new=retry_once),
    ):
        stream = await service.create_response(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            max_tokens=64,
            stream=True,
            context=context,
            tenant_id="tenant-a",
        )
        await stream.aclose()

    assert prepare.await_count == 2
    first_key = prepare.await_args_list[0].kwargs["event_key"]
    second_key = prepare.await_args_list[1].kwargs["event_key"]
    assert second_key == f"{first_key}:retry:2"
    assert mark_started.await_args_list[0].args == (first_attempt,)
    assert mark_started.await_args_list[1].args == (second_attempt,)
    assert all(call.kwargs["num_retries"] == 0 for call in provider_call.await_args_list)
    recorded_attempts = [call.kwargs["provider_budget_attempt"] for call in record_usage.await_args_list]
    assert recorded_attempts == [first_attempt, second_attempt]
    assert raw_stream.closed is True


async def test_stream_accounting_failure_preserves_provider_spend_as_uncertain(monkeypatch) -> None:
    service = litellm_service.LiteLLMService.__new__(litellm_service.LiteLLMService)
    service.enable_cost_tracking = True
    manager = SimpleNamespace(record_uncertain_outcome=AsyncMock(return_value=True))
    attempt = litellm_service._ProviderBudgetAttempt(
        manager=manager,
        admitted=SimpleNamespace(plan=SimpleNamespace(operation_id=uuid.uuid4())),
    )
    release_legacy = AsyncMock()
    monkeypatch.setattr(service, "_extract_stream_usage_tokens", AsyncMock(side_effect=RuntimeError("bad usage")))
    monkeypatch.setattr(litellm_service, "_release_budget_reservation_bundle", release_legacy)

    with pytest.raises(RuntimeError, match="bad usage"):
        await service._record_stream_usage_accounting(
            response_metadata={},
            last_chunk_usage=None,
            messages=[],
            collected_content=[],
            collected_reasoning=[],
            tool_call_slots={},
            model="openai/gpt-5.4",
            observed_model="openai/gpt-5.4",
            context=None,
            reasoning_effort=None,
            requested_service_tier=None,
            actual_service_tier=None,
            provider_reported_service_tier=None,
            llmobs_operation="responses_api",
            tenant_id="tenant-a",
            completed=True,
            stream_error_type=None,
            stream_start=0.0,
            first_token_time=None,
            usage_event_key="usage-stream-1",
            budget_reservations=litellm_service._BudgetReservationBundle(),
            provider_budget_attempt=attempt,
        )

    manager.record_uncertain_outcome.assert_awaited_once()
    uncertain_event = manager.record_uncertain_outcome.await_args.kwargs["usage_event"]
    assert uncertain_event.usage_event_key == "usage-stream-1"
    assert uncertain_event.success is False
    assert uncertain_event.metadata["accounting_failed"] is True
    release_legacy.assert_not_awaited()
