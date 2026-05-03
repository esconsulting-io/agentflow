"""
Tests for LiteLLMService core create_chat_completion logic.

Covers model validation, message normalization, response_format guardrails,
temperature normalization, budget enforcement, and token counting fallback.
Only litellm.acompletion is mocked; internal methods are exercised for real.
"""

from __future__ import annotations

import asyncio
import contextlib
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]


# ---------------------------------------------------------------------------
# Fixture: build a LiteLLMService with litellm side-effects suppressed
# ---------------------------------------------------------------------------


@pytest.fixture()
def service():
    """Create a LiteLLMService with litellm global config writes suppressed."""
    with patch("framework.llm.litellm_service.litellm"):
        from framework.llm.litellm_service import LiteLLMService

        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4"
        svc.request_timeout = 60
        svc.enable_token_counting = True
        svc.enable_cost_tracking = True
        svc.enable_overhead_monitoring = False
        svc._tenant_llm_service = None
        svc._llm_semaphore = asyncio.Semaphore(1)
        return svc


# ---------------------------------------------------------------------------
# 1. create_chat_completion requires model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_chat_completion_requires_model(service):
    service.default_model = ""
    with pytest.raises(ValueError, match="Model must be specified"):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="",
            temperature=0.7,
        )


@pytest.mark.asyncio
async def test_streaming_chat_completion_aclose_releases_llm_slot_before_iteration(service):
    async def _fake_stream():
        if False:
            yield SimpleNamespace(choices=[])

    async def _acquire_available_slot() -> None:
        await asyncio.wait_for(service._llm_semaphore.acquire(), timeout=0.05)
        service._llm_semaphore.release()

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=_fake_stream())
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
        )

        mock_litellm.acompletion.assert_awaited_once()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(service._llm_semaphore.acquire(), timeout=0.01)
        await stream.aclose()
        await _acquire_available_slot()


# ---------------------------------------------------------------------------
# 2. Message normalization skips copy when messages already valid (fast-path)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normalization_fast_path_skips_when_already_valid(service):
    """When all messages are dicts with string roles and no name on non-user,
    the fast-path should still produce correct messages passed to acompletion."""
    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "hello"},
    ]

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        result = await service.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
        )

    # The response should be the fake one
    assert result is fake_response
    # acompletion should have been called with messages containing the same roles
    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    assert passed_messages[0]["role"] == "system"
    assert passed_messages[1]["role"] == "user"


# ---------------------------------------------------------------------------
# 3. Message normalization converts Enum roles to strings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normalization_converts_enum_roles():
    """Enum roles (e.g., from Pydantic models) are converted to string values."""
    from framework.llm.litellm_service import LiteLLMService

    class Role(Enum):
        USER = "user"
        ASSISTANT = "assistant"

    messages = [
        {"role": Role.USER, "content": "hello"},
    ]

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.Semaphore(1)

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=2),
        ),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
        )

    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    assert passed_messages[0]["role"] == "user"


# ---------------------------------------------------------------------------
# 4. Message normalization strips 'name' from non-user roles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normalization_strips_name_from_non_user_roles():
    """'name' field is stripped from system/assistant messages for provider compat."""
    from framework.llm.litellm_service import LiteLLMService

    messages = [
        {"role": "system", "content": "system prompt", "name": "should_be_stripped"},
        {"role": "user", "content": "hello", "name": "should_stay"},
    ]

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.Semaphore(1)

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
        )

    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    system_msg = passed_messages[0]
    user_msg = passed_messages[1]
    assert "name" not in system_msg
    assert user_msg.get("name") == "should_stay"


# ---------------------------------------------------------------------------
# 5. Invalid message (not a dict) raises ValueError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_message_not_dict_raises(service):
    with pytest.raises(ValueError, match="must be a dictionary"):
        await service.create_chat_completion(
            messages=["not a dict"],  # type: ignore
            model="openai/gpt-5.4",
            temperature=0.7,
        )


# ---------------------------------------------------------------------------
# 6. Missing role raises ValueError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_role_raises(service):
    with pytest.raises(ValueError, match="missing required 'role' field"):
        await service.create_chat_completion(
            messages=[{"content": "no role"}],
            model="openai/gpt-5.4",
            temperature=0.7,
        )


# ---------------------------------------------------------------------------
# 7. JSON response_format prepends guardrail system message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_json_response_format_prepends_guardrail():
    """When response_format is json_object, a guardrail system message is prepended."""
    from framework.llm.litellm_service import LiteLLMService

    messages = [{"role": "user", "content": "give me json"}]

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.Semaphore(1)

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="{}", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            response_format={"type": "json_object"},
        )

    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    assert passed_messages[0]["role"] == "system"
    assert "JSON" in passed_messages[0]["content"]
    assert passed_messages[1]["role"] == "user"


# ---------------------------------------------------------------------------
# 8. Temperature normalization is applied
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_temperature_normalization_applied():
    """normalize_llm_parameters is called and its output used for the request."""
    from framework.llm.litellm_service import LiteLLMService

    messages = [{"role": "user", "content": "hello"}]

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.Semaphore(1)

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    def _normalize(_model_name, **params):
        params["temperature"] = 0.42  # Override temperature
        return params

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=_normalize),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.9,
            stream=False,
        )

    call_kwargs = mock_litellm.acompletion.call_args
    assert call_kwargs.kwargs.get("temperature") == 0.42


@pytest.mark.asyncio
async def test_non_stream_completion_enqueues_usage_event(service):
    """Successful non-stream calls write both live spend and durable usage telemetry."""
    from framework.observability.usage_context import request_principal_type, request_user_id

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=2),
        ),
    )
    fake_breakdown = {
        "input_cost_usd": 0.01,
        "output_cost_usd": 0.02,
        "cached_cost_usd": 0.003,
        "cache_write_cost_usd": 0.004,
        "total_cost_usd": 0.037,
        "pricing_version": "test-pricing",
    }

    user_token = request_user_id.set("auth0|alice")
    principal_token = request_principal_type.set("human")
    try:
        with (
            patch("framework.llm.litellm_service.litellm") as mock_litellm,
            patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
            patch("framework.llm.litellm_service.resolve_tenant_api_key", new=AsyncMock(return_value=None)),
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
            ),
            patch("framework.llm.litellm_service.compute_cost", return_value=fake_breakdown),
            patch("framework.llm.litellm_service.record_tenant_spend", new=AsyncMock()) as tenant_spend,
            patch("framework.llm.litellm_service.record_user_spend", new=AsyncMock()) as user_spend,
            patch("framework.llm.litellm_service.enqueue_outbox", new=AsyncMock()) as enqueue,
            patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.llm.litellm_service.annotate_llm_span"),
            patch("framework.llm.litellm_service.annotation_context"),
            patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
            patch("framework.llm.litellm_service.build_input_data", return_value=[]),
            patch("framework.llm.litellm_service.start_span"),
            patch("framework.llm.litellm_service._emit_llm_histograms_async"),
            patch("framework.observability.metrics.MetricsClient.get"),
        ):
            mock_litellm.acompletion = AsyncMock(return_value=fake_response)
            result = await service.create_chat_completion(
                messages=[{"role": "user", "content": "hello"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=False,
                tenant_id="tenant-123",
            )
    finally:
        request_principal_type.reset(principal_token)
        request_user_id.reset(user_token)

    assert result is fake_response
    tenant_spend.assert_awaited_once_with("tenant-123", 0.037)
    user_spend.assert_awaited_once_with("tenant-123", "auth0|alice", 0.037)
    enqueue.assert_awaited_once()
    handler_name, payload = enqueue.await_args.args
    assert handler_name == "record_llm_usage"
    assert payload["tenant_name"] == "tenant-123"
    assert payload["user_id"] == "auth0|alice"
    assert payload["principal_type"] == "human"
    assert payload["provider"] == "openai"
    assert payload["model_name"] == "openai/gpt-5.4"
    assert payload["input_tokens"] == 10
    assert payload["output_tokens"] == 5
    assert payload["reasoning_tokens"] == 2
    assert payload["input_cost_usd"] == pytest.approx(0.01)
    assert payload["cached_cost_usd"] == pytest.approx(0.003)
    assert payload["cache_write_cost_usd"] == pytest.approx(0.004)
    assert payload["total_cost_usd"] == pytest.approx(0.037)
    assert payload["pricing_version"] == "test-pricing"
    assert payload["success"] is True


def test_usage_agent_name_ignores_generic_event_metadata():
    """Usage attribution should only use explicit agent names, not UI labels."""
    from framework.llm.litellm_service import _resolve_usage_agent_name
    from framework.models.executable import EventMetadata, ExecutionContext

    generic_context = ExecutionContext(
        call_id="call-1",
        metadata=EventMetadata(display_name="LLM Chat", label="Streaming response"),
    )
    assert _resolve_usage_agent_name(generic_context) is None

    explicit_context = ExecutionContext(
        call_id="call-2",
        metadata=EventMetadata(additional_data={"agent_name": "MainAgent"}),
    )
    assert _resolve_usage_agent_name(explicit_context) == "MainAgent"
    assert _resolve_usage_agent_name(SimpleNamespace(agent_name="RecordsAgent")) == "RecordsAgent"


# ---------------------------------------------------------------------------
# 9. Budget enforcement raises when exceeded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_budget_enforcement_blocks_requests_when_tenant_spend_hits_limit():
    """Budget checks should reject requests before any provider call is attempted.

    Raises the typed :class:`TenantBudgetExceeded` exception (not a bare
    ``RuntimeError``) — the FastAPI exception handler in ``app/asgi.py``
    maps that exact type to a structured HTTP 429.
    """
    from framework.llm.litellm_service import TenantBudgetExceeded, check_and_reserve_tenant_capacity

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    with (
        patch("framework.llm.litellm_service._effective_budget_cap", _fake_cap),
        patch("framework.llm.litellm_service._tenant_spend", {"budget:tenant-123:2026-04": 100.0}),
        patch("framework.llm.litellm_service._budget_key", return_value="budget:tenant-123:2026-04"),
        pytest.raises(TenantBudgetExceeded) as excinfo,
    ):
        await check_and_reserve_tenant_capacity("tenant-123")
    assert excinfo.value.tenant_id == "tenant-123"
    assert excinfo.value.current_spend == 100.0
    assert excinfo.value.limit == 100.0


@pytest.mark.asyncio
async def test_record_llm_usage_event_enqueues_inside_explicit_tenant_scope():
    from framework.llm.litellm_service import record_llm_usage_event

    scoped_tenants: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_tenant_context(tenant_id: str):
        scoped_tenants.append(tenant_id)
        yield

    with (
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch("framework.llm.litellm_service.enqueue_outbox", new=AsyncMock()) as enqueue,
    ):
        await record_llm_usage_event(
            tenant_id="tenant-a",
            context=SimpleNamespace(conversation_id="conv_1", call_id="call_1"),
            model="openai/gpt-5.4",
            input_tokens=10,
            output_tokens=5,
            cached_tokens=0,
            cache_write_tokens=0,
            success=True,
        )

    assert scoped_tenants == ["tenant-a"]
    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[1]["tenant_name"] == "tenant-a"


@pytest.mark.asyncio
async def test_effective_budget_cap_uses_explicit_tenant_scope_on_context_mismatch():
    from framework.llm.litellm_service import _effective_budget_cap

    scoped_tenants: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_tenant_context(tenant_id: str):
        scoped_tenants.append(tenant_id)
        yield

    async def fake_get_effective_monthly_budget() -> float:
        return 7.0

    with (
        patch("framework.database.connection.get_current_tenant", return_value="tenant-b"),
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch(
            "framework.services.tenant_config_service.get_effective_monthly_budget",
            fake_get_effective_monthly_budget,
        ),
    ):
        cap = await _effective_budget_cap("tenant-a")

    assert cap == pytest.approx(7.0)
    assert scoped_tenants == ["tenant-a"]


@pytest.mark.asyncio
async def test_effective_user_budget_cap_uses_explicit_tenant_scope_on_context_mismatch():
    from framework.llm.litellm_service import _effective_user_budget_cap

    scoped_tenants: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_tenant_context(tenant_id: str):
        scoped_tenants.append(tenant_id)
        yield

    async def fake_get_effective_user_monthly_budget(user_id: str) -> float:
        assert user_id == "auth0|alice"
        return 3.0

    with (
        patch("framework.database.connection.get_current_tenant", return_value="tenant-b"),
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch(
            "framework.services.user_budget_service.get_effective_user_monthly_budget",
            fake_get_effective_user_monthly_budget,
        ),
    ):
        cap = await _effective_user_budget_cap("tenant-a", "auth0|alice")

    assert cap == pytest.approx(3.0)
    assert scoped_tenants == ["tenant-a"]


# ---------------------------------------------------------------------------
# 10. Token counting fallback returns 0 when counter unavailable
# ---------------------------------------------------------------------------


def test_token_counter_fallback_returns_zero():
    """_litellm_token_counter returns 0 when litellm.token_counter is not available."""
    from framework.llm.litellm_service import _litellm_token_counter

    with patch("framework.llm.litellm_service._litellm_any") as mock_any:
        mock_any.token_counter = None  # simulate missing function
        result = _litellm_token_counter(model="openai/gpt-5.4", text="hello world")

    assert result == 0
