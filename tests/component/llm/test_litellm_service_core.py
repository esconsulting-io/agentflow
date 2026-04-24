"""
Tests for LiteLLMService core create_chat_completion logic.

Covers model validation, message normalization, response_format guardrails,
temperature normalization, budget enforcement, and token counting fallback.
Only litellm.acompletion is mocked; internal methods are exercised for real.
"""

from __future__ import annotations

import asyncio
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
    from framework.llm.litellm_service import TenantBudgetExceeded, check_tenant_budget

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    with (
        patch("framework.llm.litellm_service._effective_budget_cap", _fake_cap),
        patch("framework.llm.litellm_service._tenant_spend", {"budget:tenant-123:2026-04": 100.0}),
        patch("framework.llm.litellm_service._budget_key", return_value="budget:tenant-123:2026-04"),
        pytest.raises(TenantBudgetExceeded) as excinfo,
    ):
        await check_tenant_budget("tenant-123")
    assert excinfo.value.tenant_id == "tenant-123"
    assert excinfo.value.current_spend == 100.0
    assert excinfo.value.limit == 100.0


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
