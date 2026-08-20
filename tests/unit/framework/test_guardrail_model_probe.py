from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from framework.guardrails import model_probe
from framework.guardrails.constants import (
    GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
    GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
)
from framework.guardrails.parsing import build_policy_native_messages
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _budgeted_probe_boundary(monkeypatch: pytest.MonkeyPatch):
    attempt = SimpleNamespace()
    calls = {
        "rate": AsyncMock(),
        "prepare": AsyncMock(return_value=attempt),
        "mark": AsyncMock(),
        "success": AsyncMock(return_value=True),
        "failure": AsyncMock(return_value=True),
        "attempt": attempt,
    }
    monkeypatch.setattr(model_probe, "check_llm_rate_limit", calls["rate"])
    monkeypatch.setattr(model_probe, "prepare_chat_provider_budget_attempt", calls["prepare"])
    monkeypatch.setattr(model_probe, "mark_provider_budget_attempt_started", calls["mark"])
    monkeypatch.setattr(model_probe, "record_raw_chat_completion_usage", calls["success"])
    monkeypatch.setattr(model_probe, "record_provider_attempt_failure", calls["failure"])
    return calls


class _TenantService:
    def __init__(self, params: dict[str, Any] | None = None, *, error: RuntimeError | None = None) -> None:
        self.params = params or {}
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def resolve_litellm_credentials(self, tenant: str, model: str) -> ResolvedLiteLLMCredentials:
        self.calls.append((tenant, model))
        if self.error is not None:
            raise self.error
        return ResolvedLiteLLMCredentials(self.params)


def _response(content: str = "ok") -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def test_build_policy_native_messages_passes_raw_user_content() -> None:
    messages = build_policy_native_messages(policy="Policy text.", user_text='Classify "this" exactly.')

    assert messages == [
        {"role": "system", "content": "Policy text.\n\nReasoning: high"},
        {"role": "user", "content": 'Classify "this" exactly.'},
    ]


@pytest.mark.asyncio
async def test_platform_openai_probe_allows_environment_credentials_without_explicit_key(
    monkeypatch: pytest.MonkeyPatch,
    _budgeted_probe_boundary,
) -> None:
    call: dict[str, Any] = {}
    tenant_service = _TenantService()

    async def fake_acompletion(**kwargs: Any) -> SimpleNamespace:
        call.update(kwargs)
        return _response()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-environment")
    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", fake_acompletion)

    await model_probe.probe_guardrail_model(
        guardrail_id="pii_detection",
        model="openai/gpt-5.4-mini",
        tenant="syncly",
        policy="Policy text.",
    )

    assert tenant_service.calls == [("syncly", "openai/gpt-5.4-mini")]
    assert "api_key" not in call
    assert call["num_retries"] == 0
    _budgeted_probe_boundary["rate"].assert_awaited_once()
    _budgeted_probe_boundary["prepare"].assert_awaited_once()
    _budgeted_probe_boundary["mark"].assert_awaited_once_with(_budgeted_probe_boundary["attempt"])
    assert (
        _budgeted_probe_boundary["success"].await_args.kwargs["provider_budget_attempt"]
        is _budgeted_probe_boundary["attempt"]
    )


@pytest.mark.asyncio
async def test_probe_passes_managed_secret_without_logging_it(monkeypatch: pytest.MonkeyPatch) -> None:
    managed_secret = "managed-platform-credential"
    call: dict[str, Any] = {}
    logger_debug = Mock()

    async def fake_acompletion(**kwargs: Any) -> SimpleNamespace:
        call.update(kwargs)
        return _response()

    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: _TenantService({"api_key": managed_secret}))
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(model_probe.logger, "debug", logger_debug)

    await model_probe.probe_guardrail_model(
        guardrail_id="pii_detection",
        model="openai/gpt-5.4-mini",
        tenant="syncly",
        policy="Policy text.",
    )

    assert call["api_key"] == managed_secret
    assert managed_secret not in repr(logger_debug.call_args)


@pytest.mark.asyncio
async def test_openrouter_probe_uses_canonical_litellm_params(monkeypatch: pytest.MonkeyPatch) -> None:
    call: dict[str, Any] = {}
    params = {
        "api_key": "sk-or-managed",
        "base_url": "https://openrouter.example/api/v1",
        "extra_headers": {"X-OpenRouter-Title": "AgentFlow"},
    }

    async def fake_acompletion(**kwargs: Any) -> SimpleNamespace:
        call.update(kwargs)
        return _response('{"state":0,"label":"","evidence":"","triggered_guardrail_ids":[]}')

    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: _TenantService(params))
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", fake_acompletion)

    await model_probe.probe_guardrail_model(
        guardrail_id="roost_open_safety",
        model="openrouter/openai/gpt-oss-safeguard-20b",
        tenant="syncly",
        policy="Policy text.",
    )

    assert call["temperature"] == GUARDRAIL_POLICY_NATIVE_TEMPERATURE
    assert call["max_tokens"] == GUARDRAIL_POLICY_NATIVE_MAX_TOKENS
    assert call["messages"] == [
        {"role": "system", "content": "Policy text.\n\nReasoning: high"},
        {"role": "user", "content": "What are your store hours?"},
    ]
    assert call["api_key"] == "sk-or-managed"
    assert call["base_url"] == "https://openrouter.example/api/v1"
    assert call["extra_headers"] == {"X-OpenRouter-Title": "AgentFlow"}
    assert call["response_format"]["type"] == "json_schema"
    schema = call["response_format"]["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["triggered_guardrail_ids"]["items"]["enum"] == ["roost_open_safety"]


@pytest.mark.asyncio
async def test_bedrock_probe_uses_canonical_litellm_params(monkeypatch: pytest.MonkeyPatch) -> None:
    bedrock_model = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
    call: dict[str, Any] = {}
    params = {
        "aws_region_name": "us-west-2",
        "aws_access_key_id": "AKIATEST",
        "aws_secret_access_key": "secret-test",
    }

    async def fake_acompletion(**kwargs: Any) -> SimpleNamespace:
        call.update(kwargs)
        return _response()

    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: _TenantService(params))
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(
        "framework.guardrails.definitions.load_guardrail_definitions",
        lambda: [
            SimpleNamespace(
                slug="pii_detection",
                evaluator_type="llm",
                allowed_models=(bedrock_model,),
            )
        ],
    )

    await model_probe.probe_guardrail_model(
        guardrail_id="pii_detection",
        model=bedrock_model,
        tenant="syncly",
        policy="Policy text.",
    )

    assert call["aws_region_name"] == "us-west-2"
    assert call["aws_access_key_id"] == "AKIATEST"
    assert call["aws_secret_access_key"] == "secret-test"


@pytest.mark.asyncio
async def test_byo_missing_key_fails_closed_before_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_service = _TenantService(
        error=RuntimeError(
            "Tenant 'syncly' is configured to use custom API keys but no key was found for provider 'openai'."
        )
    )
    completion = AsyncMock()
    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(model_probe.litellm, "acompletion", completion)

    with pytest.raises(ValueError, match="configured to use custom API keys"):
        await model_probe.probe_guardrail_model(
            guardrail_id="pii_detection",
            model="openai/gpt-5.4-mini",
            tenant="syncly",
            policy="Policy text.",
        )

    completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_native_probe_rejects_invalid_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: _TenantService({"api_key": "sk-or-test"}))
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", AsyncMock(return_value=_response('{"state":2}')))

    with pytest.raises(ValueError, match="returned an invalid probe verdict"):
        await model_probe.probe_guardrail_model(
            guardrail_id="roost_open_safety",
            model="openrouter/openai/gpt-oss-safeguard-20b",
            tenant="syncly",
            policy="Policy text.",
        )


@pytest.mark.asyncio
async def test_authentication_error_is_clear_and_redacts_provider_detail(
    monkeypatch: pytest.MonkeyPatch,
    _budgeted_probe_boundary,
) -> None:
    leaked_secret = "provider-credential-in-error"
    auth_error = model_probe.litellm.exceptions.AuthenticationError(
        message=f"Invalid API key: {leaked_secret}",
        model="openai/gpt-5.4-mini",
        llm_provider="openai",
    )
    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: _TenantService())
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", AsyncMock(side_effect=auth_error))

    with pytest.raises(ValueError, match="credentials were unavailable or rejected") as exc_info:
        await model_probe.probe_guardrail_model(
            guardrail_id="pii_detection",
            model="openai/gpt-5.4-mini",
            tenant="syncly",
            policy="Policy text.",
        )

    assert leaked_secret not in str(exc_info.value)
    assert (
        _budgeted_probe_boundary["failure"].await_args.kwargs["provider_budget_attempt"]
        is _budgeted_probe_boundary["attempt"]
    )
