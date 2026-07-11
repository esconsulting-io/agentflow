import asyncio
import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def test_redacted_provider_exc_info_sanitizes_observability_exception_value():
    from framework.llm import litellm_service

    secret = "provider-test-secret"

    try:
        raise RuntimeError(f"provider rejected request api_key={secret} authorization: Bearer abcdefghijklmnop")
    except RuntimeError as exc:
        exc_info = litellm_service._redacted_provider_exc_info(exc)
        original_traceback = exc.__traceback__

    assert exc_info[0] is litellm_service.RedactedProviderDiagnosticError
    assert isinstance(exc_info[1], litellm_service.RedactedProviderDiagnosticError)
    assert exc_info[2] is original_traceback
    message = str(exc_info[1])
    assert "RuntimeError:" in message
    assert secret not in message
    assert "abcdefghijklmnop" not in message
    assert "api_key=[REDACTED]" in message
    assert "authorization: [REDACTED]" in message


def test_extract_cache_tokens_rejects_malformed_present_values():
    from framework.llm import litellm_service

    with pytest.raises(ValueError, match="cached_tokens"):
        litellm_service._extract_cache_tokens(SimpleNamespace(prompt_tokens_details={"cached_tokens": 1.5}))
    with pytest.raises(ValueError, match="prompt_tokens_details"):
        litellm_service._extract_cache_tokens(SimpleNamespace(prompt_tokens_details=[]))


def test_extract_reasoning_tokens_rejects_malformed_present_values():
    from framework.llm import litellm_service

    with pytest.raises(ValueError, match="reasoning_tokens"):
        litellm_service._extract_reasoning_tokens(SimpleNamespace(completion_tokens_details={"reasoning_tokens": -1}))
    with pytest.raises(ValueError, match="completion_tokens_details"):
        litellm_service._extract_reasoning_tokens(SimpleNamespace(completion_tokens_details=[]))


async def test_create_chat_completion_blocks_unpriced_models_before_provider_call():
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "unpriced-model"
    svc.request_timeout = 60
    svc.enable_cost_tracking = True

    async def _identity(_tenant_id, model, **_kwargs):
        return SimpleNamespace(model=model)

    with (
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new_callable=AsyncMock),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new_callable=AsyncMock,
            side_effect=_identity,
        ),
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="unpriced-model",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    # Pricing must be rejected before any provider traffic — the budget mock
    # is exercised first, but the LiteLLM call itself never fires.
    acompletion.assert_not_awaited()


async def test_create_chat_completion_blocks_unpriced_service_tier_before_provider_call():
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "gemini/gemini-2.5-pro"
    svc.request_timeout = 60
    svc.enable_cost_tracking = True

    async def _identity(_tenant_id, model, **_kwargs):
        return SimpleNamespace(model=model)

    with (
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new_callable=AsyncMock),
        patch("framework.llm.litellm_service.resolve_tenant_model", new_callable=AsyncMock, side_effect=_identity),
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="gemini/gemini-2.5-pro",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            service_tier="priority",
        )

    acompletion.assert_not_awaited()


async def test_create_response_blocks_unpriced_service_tier_before_provider_call():
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.5"
    svc.request_timeout = 60
    svc.enable_cost_tracking = True

    async def _identity(_tenant_id, model, **_kwargs):
        return SimpleNamespace(model=model)

    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", new_callable=AsyncMock, side_effect=_identity),
        patch("framework.llm.litellm_service._litellm_any.aresponses", new_callable=AsyncMock) as aresponses,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_response(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.5",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            service_tier="priority",
        )

    aresponses.assert_not_awaited()


async def test_non_stream_provider_failure_exits_tracing_span_with_redacted_exception():
    from framework.llm import litellm_service
    from framework.llm.litellm_service import LiteLLMService

    class FakeSpanContext:
        def __init__(self):
            self.exit_args = None

        def __enter__(self):
            return SimpleNamespace(set_tag=lambda *_args, **_kwargs: None)

        def __exit__(self, *args):
            self.exit_args = args
            return False

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    svc.request_timeout = 60
    svc.enable_cost_tracking = False
    svc.enable_token_counting = False
    svc.enable_overhead_monitoring = False
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)
    secret = "provider-test-secret"
    span_context = FakeSpanContext()

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4o")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new=AsyncMock()),
        patch("framework.llm.litellm_service.install_shared_http_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.start_span", return_value=span_context),
        patch("framework.llm.litellm_service._record_llm_usage_event", new=AsyncMock()),
        patch(
            "framework.llm.litellm_service.litellm.acompletion",
            new=AsyncMock(side_effect=RuntimeError(f"provider failed api_key={secret}")),
        ),
        pytest.raises(RuntimeError),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-4o",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    assert span_context.exit_args is not None
    exc_type, exc_value, _traceback = span_context.exit_args
    assert exc_type is litellm_service.RedactedProviderDiagnosticError
    assert isinstance(exc_value, litellm_service.RedactedProviderDiagnosticError)
    assert secret not in str(exc_value)
    assert "api_key=[REDACTED]" in str(exc_value)


async def test_stream_open_requests_usage_and_unstarted_close_releases_budget():
    from framework.llm.litellm_service import LiteLLMService, _BudgetReservation, _BudgetReservationBundle

    class FakeStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    class FakeSpanContext:
        def __init__(self):
            self.exited = False

        def __enter__(self):
            return SimpleNamespace(set_tag=lambda *_args, **_kwargs: None)

        def __exit__(self, *_args):
            self.exited = True
            return False

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    svc.request_timeout = 60
    svc.enable_cost_tracking = False
    svc.enable_token_counting = False
    svc.enable_overhead_monitoring = False
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)
    raw_stream = FakeStream()
    span_context = FakeSpanContext()
    finish_span = MagicMock()
    reservations = _BudgetReservationBundle(
        tenant=_BudgetReservation(key="budget_reservation:tenant-a:2099-01", amount=1.0)
    )

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4o")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch("framework.llm.litellm_service._release_budget_reservation_bundle", new=AsyncMock()) as release_bundle,
        patch("framework.llm.litellm_service.release_budget_reservation", new=AsyncMock()) as release,
        patch("framework.llm.litellm_service.install_shared_http_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.llm.litellm_service.finish_llm_span", finish_span),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.start_span", return_value=span_context),
        patch(
            "framework.llm.litellm_service.litellm.acompletion",
            new=AsyncMock(return_value=raw_stream),
        ) as completion,
    ):
        stream = await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-4o",
            temperature=0.7,
            stream=True,
            tenant_id="tenant-a",
        )
        assert completion.await_args.kwargs["stream_options"] == {"include_usage": True}

        await stream.aclose()

    release_bundle.assert_awaited_once_with(
        reservations,
        model="openai/gpt-4o",
        operation="chat_completion",
        raise_on_exhaustion=False,
    )
    release.assert_not_awaited()
    assert raw_stream.closed is True
    assert span_context.exited is True
    finish_span.assert_called_once()


async def test_chat_stream_unstarted_close_finishes_spans_when_budget_release_fails():
    from framework.llm.litellm_service import LiteLLMService, _BudgetReservation, _BudgetReservationBundle

    class FakeStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    class FakeSpanContext:
        def __init__(self):
            self.exited = False

        def __enter__(self):
            return SimpleNamespace(set_tag=lambda *_args, **_kwargs: None)

        def __exit__(self, *_args):
            self.exited = True
            return False

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    svc.request_timeout = 60
    svc.enable_cost_tracking = False
    svc.enable_token_counting = False
    svc.enable_overhead_monitoring = False
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)
    raw_stream = FakeStream()
    span_context = FakeSpanContext()
    finish_span = MagicMock()
    reservations = _BudgetReservationBundle(
        tenant=_BudgetReservation(key="budget_reservation:tenant-a:2099-01", amount=1.0)
    )

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4o")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch(
            "framework.llm.litellm_service._release_budget_reservation_bundle",
            new=AsyncMock(side_effect=RuntimeError("budget release failed")),
        ) as release_bundle,
        patch("framework.llm.litellm_service.release_budget_reservation", new=AsyncMock()) as release,
        patch("framework.llm.litellm_service.install_shared_http_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.llm.litellm_service.finish_llm_span", finish_span),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.start_span", return_value=span_context),
        patch("framework.llm.litellm_service.logger.error") as log_error,
        patch("framework.llm.litellm_service.litellm.acompletion", new=AsyncMock(return_value=raw_stream)),
    ):
        stream = await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-4o",
            temperature=0.7,
            stream=True,
            tenant_id="tenant-a",
        )

        await stream.aclose()

    release_bundle.assert_awaited_once_with(
        reservations,
        model="openai/gpt-4o",
        operation="chat_completion",
        raise_on_exhaustion=False,
    )
    release.assert_not_awaited()
    assert raw_stream.closed is True
    assert span_context.exited is True
    finish_span.assert_called_once()
    assert any(
        call.kwargs.get("event") == "llm.stream_unstarted_close.budget_release_failed"
        for call in log_error.call_args_list
    )


async def test_responses_stream_unstarted_close_releases_budget_and_finishes_spans():
    from framework.llm.litellm_service import LiteLLMService, _BudgetReservation, _BudgetReservationBundle

    class FakeStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    class FakeSpanContext:
        def __init__(self):
            self.exited = False

        def __enter__(self):
            return SimpleNamespace(set_tag=lambda *_args, **_kwargs: None)

        def __exit__(self, *_args):
            self.exited = True
            return False

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    svc.request_timeout = 60
    svc.enable_cost_tracking = False
    svc.enable_token_counting = False
    svc.enable_overhead_monitoring = False
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)
    raw_stream = FakeStream()
    span_context = FakeSpanContext()
    finish_span = MagicMock()
    reservations = _BudgetReservationBundle(
        tenant=_BudgetReservation(key="budget_reservation:tenant-a:2099-01", amount=1.0)
    )

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4o")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch("framework.llm.litellm_service._release_budget_reservation_bundle", new=AsyncMock()) as release_bundle,
        patch("framework.llm.litellm_service.release_budget_reservation", new=AsyncMock()) as release,
        patch("framework.llm.litellm_service.install_shared_http_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.llm.litellm_service.finish_llm_span", finish_span),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.start_span", return_value=span_context),
        patch("framework.llm.litellm_service._litellm_any.aresponses", new=AsyncMock(return_value=raw_stream)),
    ):
        stream = await svc.create_response(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-4o",
            temperature=0.7,
            stream=True,
            tenant_id="tenant-a",
            response_metadata={},
        )

        await stream.aclose()

    release_bundle.assert_awaited_once_with(
        reservations,
        model="openai/gpt-4o",
        operation="responses_api",
        raise_on_exhaustion=False,
    )
    release.assert_not_awaited()
    assert raw_stream.closed is True
    assert span_context.exited is True
    finish_span.assert_called_once()


async def test_unstarted_close_empty_bundle_does_not_fall_back_to_contextvar_release():
    from framework.llm import litellm_service

    with patch("framework.llm.litellm_service.release_budget_reservation", new=AsyncMock()) as release:
        released = await litellm_service._release_stream_open_budget_reservation(
            litellm_service._BudgetReservationBundle(),
            tenant_id="tenant-a",
            user_id="auth0|alice",
            model="openai/gpt-4o",
            operation="chat_completion",
        )

    assert released is True
    release.assert_not_awaited()


async def test_managed_stream_logs_unstarted_close_failure():
    from framework.llm import litellm_service

    class FakeStream:
        def __init__(self):
            self.closed = False

        async def aclose(self):
            self.closed = True

    def _on_unstarted_close():
        raise RuntimeError("budget release failed")

    raw_stream = FakeStream()
    managed_stream = litellm_service._ManagedStream(
        raw_stream,
        cleanup=None,
        on_unstarted_close=_on_unstarted_close,
    )

    with patch("framework.llm.litellm_service.logger.error") as log_error:
        await managed_stream.aclose()

    assert raw_stream.closed is True
    log_error.assert_called_once()
    assert log_error.call_args.kwargs["event"] == "llm.stream_unstarted_close.failed"


def test_cost_breakdown_falls_back_to_requested_model_floor():
    from framework.llm import litellm_service

    def _fake_compute_cost(*, model_name, **_kwargs):
        if model_name == "openai/gpt-4o-drifted":
            raise KeyError(model_name)
        assert model_name == "openai/gpt-4o"
        return {
            "input_cost_usd": 0.001,
            "output_cost_usd": 0.002,
            "cached_cost_usd": 0.0,
            "cache_write_cost_usd": 0.0,
            "total_cost_usd": 0.003,
            "pricing_version": "test",
            "pricing_basis": {"model": model_name},
        }

    with patch("framework.llm.litellm_service.compute_cost", side_effect=_fake_compute_cost):
        breakdown, failed = litellm_service._cost_breakdown_with_requested_floor(
            model_name="openai/gpt-4o-drifted",
            requested_model_name="openai/gpt-4o",
            input_tokens=10,
            output_tokens=5,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
        )

    assert failed is True
    assert breakdown is not None
    assert breakdown["total_cost_usd"] == 0.003
    assert breakdown["pricing_basis"]["cost_accounting_fallback"] == "requested_model_floor"
    assert breakdown["pricing_basis"]["unpriced_provider_model_name"] == "openai/gpt-4o-drifted"


def test_openrouter_cost_breakdown_bills_requested_route_not_observed_provider_model():
    from framework.llm import litellm_service

    def _fake_compute_cost(*, model_name, **_kwargs):
        assert model_name == "openrouter/openai/gpt-5.4-nano"
        return {
            "input_cost_usd": 0.0002,
            "output_cost_usd": 0.00125,
            "cached_cost_usd": 0.0,
            "cache_write_cost_usd": 0.0,
            "total_cost_usd": 0.00145,
            "pricing_version": "test",
            "pricing_basis": {"model": model_name},
        }

    with patch("framework.llm.litellm_service.compute_cost", side_effect=_fake_compute_cost):
        breakdown, failed = litellm_service._cost_breakdown_with_requested_floor(
            model_name="openai/gpt-5.4-nano",
            requested_model_name="openrouter/openai/gpt-5.4-nano",
            input_tokens=1000,
            output_tokens=1000,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
        )

    assert failed is False
    assert breakdown is not None
    assert breakdown["total_cost_usd"] == 0.00145
    assert breakdown["pricing_basis"]["model"] == "openrouter/openai/gpt-5.4-nano"
    assert breakdown["pricing_basis"]["router_provider"] == "openrouter"
    assert breakdown["pricing_basis"]["requested_model_name"] == "openrouter/openai/gpt-5.4-nano"
    assert breakdown["pricing_basis"]["observed_provider_model_name"] == "openai/gpt-5.4-nano"
    assert "cost_accounting_fallback" not in breakdown["pricing_basis"]


def test_openrouter_pricing_basis_records_reported_cost_as_diagnostic_only():
    from framework.llm import litellm_service

    result = SimpleNamespace(
        _hidden_params={
            "additional_headers": {
                "llm_provider-x-litellm-response-cost": "0.000123",
                "x-generation-id": "generation-123",
            }
        }
    )

    basis = litellm_service._annotate_openrouter_pricing_basis(
        {"model": "openrouter/openai/gpt-5.4-nano"},
        requested_model_name="openrouter/openai/gpt-5.4-nano",
        observed_model_name="openai/gpt-5.4-nano",
        result=result,
    )

    assert basis["openrouter_reported_cost_usd"] == 0.000123
    assert basis["openrouter_reported_cost_is_diagnostic"] is True
    assert basis["openrouter_generation_id"] == "generation-123"


async def test_create_chat_completion_blocks_byo_remap_to_unpriced_model():
    """BYO tenant policy can rewrite the requested model. The pricing guard
    must check the *resolved* model so a remap to an unpriced target is
    rejected at preflight, not after the provider call already spent money."""
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o-mini"
    svc.request_timeout = 60
    svc.enable_cost_tracking = True

    async def _byo_remap(_tenant_id, _model, **_kwargs):
        # Tenant policy rewrites a priced request to an unpriced BYO target.
        return SimpleNamespace(model="custom/byo-unpriced")

    with (
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new_callable=AsyncMock),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new_callable=AsyncMock,
            side_effect=_byo_remap,
        ),
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-4o-mini",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    acompletion.assert_not_awaited()


async def test_create_chat_completion_checks_pricing_for_pre_resolved_model():
    """Pre-resolved model policy skips the DB lookup, not the pricing guard."""
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError
    from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "custom/byo-unpriced"
    svc.request_timeout = 60
    svc.enable_cost_tracking = True
    resolved_model = ResolvedTenantModel(
        model="custom/byo-unpriced",
        policy=TenantModelPolicy("byo", frozenset({"custom"}), frozenset({"custom/byo-unpriced"})),
    )

    with (
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new_callable=AsyncMock),
        patch("framework.llm.litellm_service.resolve_tenant_model", new_callable=AsyncMock) as resolve_model,
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="custom/byo-unpriced",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            _resolved_model=resolved_model,
        )

    resolve_model.assert_not_awaited()
    acompletion.assert_not_awaited()


async def test_create_response_checks_pricing_for_pre_resolved_model():
    """Agent-level model pre-resolution must not bypass Responses pricing."""
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError
    from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "custom/byo-unpriced"
    svc.request_timeout = 60
    svc.enable_cost_tracking = True
    resolved_model = ResolvedTenantModel(
        model="custom/byo-unpriced",
        policy=TenantModelPolicy("byo", frozenset({"custom"}), frozenset({"custom/byo-unpriced"})),
    )

    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", new_callable=AsyncMock) as resolve_model,
        patch("framework.llm.litellm_service._litellm_any.aresponses", new_callable=AsyncMock) as aresponses,
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_response(
            messages=[{"role": "user", "content": "hello"}],
            model="custom/byo-unpriced",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            _resolved_model=resolved_model,
        )

    resolve_model.assert_not_awaited()
    aresponses.assert_not_awaited()
    acompletion.assert_not_awaited()


async def test_create_chat_completion_blocks_tenant_allowed_unpriced_bedrock_model():
    from framework.llm.litellm_service import LiteLLMService, ModelPricingMissingError
    from framework.services.tenant_llm_service import TenantModelPolicy

    model = "bedrock/amazon.nova-pro-v1:0"
    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = model
    svc.request_timeout = 60
    svc.enable_cost_tracking = True

    policy = TenantModelPolicy("byo", frozenset({"bedrock"}), frozenset({model}))

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=model, policy=policy)),
        ),
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new=AsyncMock()),
        patch("framework.llm.litellm_service.litellm.acompletion", new=AsyncMock()) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model=model,
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    acompletion.assert_not_awaited()


async def test_create_batch_completion_returns_success_when_provider_returns_drifted_model_name():
    """``create_batch_completion`` runs ``create_chat_completion`` per item,
    so the pricing preflight against the resolved model already passed by
    the time the batch's local ``compute_cost`` call runs. If the provider
    returns a versioned variant (e.g. ``gpt-4o-2024-08-06`` for a ``gpt-4o``
    request) that isn't in the local pricing table, the batch must still
    return ``success=True`` with ``cost=None`` — discarding a successful
    provider response just because of name drift would silently drop work
    for which the spend was already recorded inside ``create_chat_completion``."""
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    svc.enable_cost_tracking = True

    drifted_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        model="gpt-4o-2024-08-06",  # versioned variant the local pricing table doesn't know
    )

    async def _create_chat_completion(**_kwargs):
        return drifted_response

    with patch.object(svc, "create_chat_completion", side_effect=_create_chat_completion):
        results = await svc.create_batch_completion(
            message_sets=[[{"role": "user", "content": "hi"}]],
            model="openai/gpt-4o",
            temperature=0.7,
        )

    assert len(results) == 1
    result = results[0]
    assert result["success"] is True
    assert result["error"] is None
    assert result["content"] == "ok"
    assert result["cost"] is None  # graceful degradation for unknown model name
    assert result["model"] == "gpt-4o-2024-08-06"


async def test_create_batch_completion_forwards_usage_event_keys_to_chat_calls():
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    svc.enable_cost_tracking = False
    calls = []

    async def _create_chat_completion(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0, total_tokens=0),
            model="openai/gpt-4o",
        )

    with patch.object(svc, "create_chat_completion", side_effect=_create_chat_completion):
        results = await svc.create_batch_completion(
            message_sets=[[{"role": "user", "content": "a"}], [{"role": "user", "content": "b"}]],
            model="openai/gpt-4o",
            temperature=0.7,
            usage_event_keys=["usage-a", "usage-b"],
        )

    assert [result["success"] for result in results] == [True, True]
    assert [call["usage_event_key"] for call in calls] == ["usage-a", "usage-b"]


async def test_stream_usage_diagnostic_includes_prompt_cache_tokens():
    from framework.llm import litellm_service
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.enable_cost_tracking = False
    svc.enable_token_counting = False
    response_metadata = {
        "_usage": {
            "input_tokens": 1000,
            "output_tokens": 25,
            "cache_read_tokens": 750,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 3,
        }
    }

    with (
        patch("framework.llm.litellm_service._record_llm_usage_event", new=AsyncMock()),
        patch("framework.llm.litellm_service.settle_budget_reservations_after_usage", new=AsyncMock()),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        await svc._record_stream_usage_accounting(
            response_metadata=response_metadata,
            last_chunk_usage=None,
            messages=[],
            collected_content=["ok"],
            collected_reasoning=[],
            tool_call_slots={},
            model="openai/gpt-5.4",
            observed_model="openai/gpt-5.4",
            context=None,
            reasoning_effort="low",
            requested_service_tier=None,
            actual_service_tier=None,
            provider_reported_service_tier=None,
            llmobs_operation="responses_api",
            tenant_id="tenant-a",
            completed=True,
            stream_error_type=None,
            stream_start=time.perf_counter(),
            first_token_time=None,
        )

    spans = response_metadata[litellm_service._TRACE_DIAGNOSTICS_KEY]["stream_model_response"]["spans"]
    usage_span = next(span for span in spans if span["name"] == "usage_cost_accounting")
    assert usage_span["result"]["input_tokens"] == 1000
    assert usage_span["result"]["cache_read_tokens"] == 750
    assert usage_span["result"]["cache_creation_tokens"] == 0
    assert usage_span["result"]["cache_hit_ratio"] == 0.75
    assert usage_span["result"]["reasoning_tokens"] == 3


async def test_create_batch_completion_redacts_provider_error_details():
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    svc.enable_cost_tracking = False
    secret = "provider-test-secret"

    async def _create_chat_completion(**_kwargs):
        raise RuntimeError(f"provider rejected request api_key={secret} authorization: Bearer abcdefghijklmnop")

    with patch.object(svc, "create_chat_completion", side_effect=_create_chat_completion):
        results = await svc.create_batch_completion(
            message_sets=[[{"role": "user", "content": "hi"}]],
            model="openai/gpt-4o",
            temperature=0.7,
        )

    assert len(results) == 1
    error = results[0]["error"]
    assert results[0]["success"] is False
    assert secret not in error
    assert "abcdefghijklmnop" not in error
    assert "api_key=[REDACTED]" in error


async def test_settle_budget_reservations_after_usage_threads_user_id_and_reports_reservation_release_failure():
    from framework.llm import litellm_service

    tenant_settlement_calls: list[str | None] = []
    user_settlement_calls: list[tuple[str | None, str | None]] = []

    async def _settle_tenant_budget_reservation(tenant_id):
        tenant_settlement_calls.append(tenant_id)

    async def _settle_user_budget_reservation(tenant_id, user_id):
        user_settlement_calls.append((tenant_id, user_id))
        raise RuntimeError("redis write failed")

    with (
        patch(
            "framework.llm.litellm_service.settle_tenant_budget_reservation",
            new=_settle_tenant_budget_reservation,
        ),
        patch("framework.llm.litellm_service.settle_user_budget_reservation", new=_settle_user_budget_reservation),
        patch("framework.llm.litellm_service.logger.error") as log_error,
        patch("framework.llm.litellm_service._emit_llm_histograms_async") as emit_histograms,
    ):
        await litellm_service.settle_budget_reservations_after_usage(
            tenant_id="tenant-a",
            user_id="user-1",
            cost=0.42,
            model="openai/gpt-4o",
            operation="chat",
        )

    assert tenant_settlement_calls == ["tenant-a"]
    assert user_settlement_calls == [("tenant-a", "user-1")]
    log_error.assert_called_once()
    assert log_error.call_args.kwargs["data"]["usage_event_enqueue_started"] is True
    emit_histograms.assert_called_once_with(
        model="openai/gpt-4o",
        histograms={},
        counters={"llm.budget_reservation_release.failed": 1},
    )


async def test_raw_chat_usage_does_not_record_live_spend_when_usage_enqueue_fails():
    from framework.llm import litellm_service

    response = SimpleNamespace(
        model="openai/gpt-5.4",
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    record_usage = AsyncMock(return_value=False)
    record_spend = AsyncMock()

    with (
        patch("framework.llm.litellm_service.record_llm_usage_event", new=record_usage),
        patch("framework.llm.litellm_service.settle_budget_reservations_after_usage", new=record_spend),
    ):
        await litellm_service.record_raw_chat_completion_usage(
            tenant_id="tenant-a",
            context=SimpleNamespace(user_id="user-1"),
            model="openai/gpt-5.4",
            response=response,
            duration_ms=12,
        )

    record_usage.assert_awaited_once()
    record_spend.assert_not_awaited()


async def test_spend_readers_delegate_to_recorded_monthly_usage():
    from framework.llm import litellm_service

    calls: list[tuple[str | None, str | None]] = []
    values = {
        ("tenant-a", None): 12.5,
        ("tenant-a", "user-1"): 3.25,
        ("tenant-a", "user-2"): 4.5,
    }

    async def _recorded_monthly_usage_spend(tenant_id: str | None, user_id: str | None = None) -> float:
        calls.append((tenant_id, user_id))
        return values[(tenant_id, user_id)]

    with patch("framework.llm.litellm_service._recorded_monthly_usage_spend", new=_recorded_monthly_usage_spend):
        assert await litellm_service.get_tenant_spend("tenant-a") == pytest.approx(12.5)
        assert await litellm_service.get_user_spend("tenant-a", "user-1") == pytest.approx(3.25)
        assert await litellm_service.get_user_spends("tenant-a", ["user-1", "user-1", "", "user-2"]) == {
            "user-1": pytest.approx(3.25),
            "user-2": pytest.approx(4.5),
        }

    assert calls == [
        ("tenant-a", None),
        ("tenant-a", "user-1"),
        ("tenant-a", "user-1"),
        ("tenant-a", "user-2"),
    ]


async def test_settle_budget_reservations_after_usage_settles_budget_reservations_in_caller_context():
    from framework.llm import litellm_service

    tenant_key = litellm_service._budget_key("tenant-a")
    user_key = litellm_service._user_budget_key("tenant-a", "user-1")
    tenant_token = litellm_service._tenant_budget_reservations.set(
        (litellm_service._BudgetReservation(key=tenant_key, amount=1.0),)
    )
    user_token = litellm_service._user_budget_reservations.set(
        (litellm_service._BudgetReservation(key=user_key, amount=1.0),)
    )
    releases: list[litellm_service._BudgetReservation] = []

    async def _release_budget_lease(reservation) -> bool:
        releases.append(reservation)
        return True

    try:
        with patch("framework.llm.litellm_service._release_budget_lease", new=_release_budget_lease):
            await litellm_service.settle_budget_reservations_after_usage(
                tenant_id="tenant-a",
                user_id="user-1",
                cost=0.42,
                model="openai/gpt-4o",
                operation="chat",
            )

        assert litellm_service._tenant_budget_reservations.get() == ()
        assert litellm_service._user_budget_reservations.get() == ()
        assert [reservation.key for reservation in releases] == [tenant_key, user_key]
    finally:
        litellm_service._tenant_budget_reservations.reset(tenant_token)
        litellm_service._user_budget_reservations.reset(user_token)


def test_join_completion_text_counts_tool_call_name_once_and_arguments():
    """The token-count fallback reads the assigned slot name (counted once even
    when a bridge resent it per delta) plus the streamed argument fragments."""
    from framework.llm import litellm_service

    slots = {
        0: {
            "id": "call_1",
            "type": "function",
            # Name was resent on every delta; the accounting slot assigns it, so
            # ``function.name`` holds it exactly once (not ``search_websearch_web``).
            "function": {"name": "search_web", "arguments": ""},
            "_argument_parts": ['{"q":', '"hi"}'],
        }
    }

    text = litellm_service._join_completion_text(["answer "], ["reasoning"], slots)

    assert text == 'answer reasoningsearch_web{"q":"hi"}'
    assert text.count("search_web") == 1
