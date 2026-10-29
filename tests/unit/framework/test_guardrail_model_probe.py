from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from framework.guardrails import model_probe
from framework.guardrails.constants import (
    GUARDRAIL_POLICY_NATIVE_MAX_TOKENS,
    GUARDRAIL_POLICY_NATIVE_TEMPERATURE,
)
from framework.llm.litellm_service import ProviderChargePlan
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _budgeted_probe_boundary(monkeypatch: pytest.MonkeyPatch):
    attempt = SimpleNamespace()
    reservations = SimpleNamespace()
    charge_plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider="openai",
        operation="chat_completion",
        effective_at=datetime(2026, 9, 7, tzinfo=timezone.utc),
        request_dimensions={},
    )
    calls = {
        "capacity": AsyncMock(return_value=reservations),
        "arm": AsyncMock(return_value=attempt),
        "release": AsyncMock(),
        "capture": AsyncMock(return_value=charge_plan),
        "success": AsyncMock(return_value=True),
        "failure": AsyncMock(return_value=True),
        "attempt": attempt,
        "reservations": reservations,
        "charge_plan": charge_plan,
    }
    monkeypatch.setattr(model_probe, "check_and_reserve_tenant_capacity", calls["capacity"])
    monkeypatch.setattr(model_probe, "arm_provider_dispatch_accounting", calls["arm"])
    monkeypatch.setattr(model_probe, "_release_budget_reservation_bundle", calls["release"])
    monkeypatch.setattr(model_probe, "capture_provider_charge_plan", calls["capture"])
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


def _response(content: str = '{"state":0,"label":"","evidence":"","triggered_guardrail_ids":[]}') -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


@pytest.mark.asyncio
async def test_platform_openai_probe_allows_environment_credentials_without_explicit_key(
    monkeypatch: pytest.MonkeyPatch,
    _budgeted_probe_boundary,
) -> None:
    call: dict[str, Any] = {}
    tenant_service = _TenantService()

    async def fake_acompletion(**kwargs: Any) -> SimpleNamespace:
        _budgeted_probe_boundary["capture"].assert_awaited_once()
        _budgeted_probe_boundary["arm"].assert_awaited_once()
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
    assert call["response_format"]["type"] == "json_schema"
    _budgeted_probe_boundary["capacity"].assert_awaited_once()
    _budgeted_probe_boundary["arm"].assert_awaited_once()
    assert (
        _budgeted_probe_boundary["success"].await_args.kwargs["provider_dispatch_attempt"]
        is _budgeted_probe_boundary["attempt"]
    )
    assert (
        _budgeted_probe_boundary["success"].await_args.kwargs["charge_plan"] is _budgeted_probe_boundary["charge_plan"]
    )
    capture_order = _budgeted_probe_boundary["capture"].await_args
    assert capture_order.kwargs["model"] == "openai/gpt-5.4-mini"
    assert capture_order.kwargs["operation"] == "chat_completion"
    assert capture_order.kwargs["tenant_id"] == "syncly"


@pytest.mark.asyncio
async def test_probe_passes_managed_secret_without_logging_it(
    monkeypatch: pytest.MonkeyPatch,
    _budgeted_probe_boundary,
) -> None:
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
    credential_reference = _budgeted_probe_boundary["success"].await_args.kwargs["credential_version_reference"]
    assert credential_reference.startswith("sha256:")
    assert managed_secret not in credential_reference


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
        {
            "role": "system",
            "content": (
                'Policy text.\n\nThe active guardrail ID is "roost_open_safety". '
                "triggered_guardrail_ids must contain only that ID for a non-clear verdict, "
                "or be empty for state=0.\n\nReasoning: high"
            ),
        },
        {"role": "user", "content": "What are your store hours?"},
    ]
    assert call["api_key"] == "sk-or-managed"
    assert call["base_url"] == "https://openrouter.example/api/v1"
    assert call["extra_headers"] == {"X-OpenRouter-Title": "AgentFlow"}
    assert call["response_format"]["type"] == "json_schema"
    schema = call["response_format"]["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["triggered_guardrail_ids"]["items"] == {"type": "string"}


@pytest.mark.asyncio
async def test_bedrock_probe_uses_canonical_litellm_params(
    monkeypatch: pytest.MonkeyPatch,
    _budgeted_probe_boundary,
) -> None:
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
    await model_probe.probe_guardrail_model(
        guardrail_id="pii_detection",
        model=bedrock_model,
        tenant="syncly",
        policy="Policy text.",
    )

    assert call["aws_region_name"] == "us-west-2"
    assert call["aws_access_key_id"] == "AKIATEST"
    assert call["aws_secret_access_key"] == "secret-test"
    assert _budgeted_probe_boundary["capture"].await_args.kwargs["request_dimensions"] == {
        "routing_type": "in_region",
        "service_tier": "default",
        "source_region": "us-west-2",
    }
    assert _budgeted_probe_boundary["capture"].await_args.kwargs["requested_cache_write_ttl"] == "5m"


@pytest.mark.asyncio
async def test_extension_priced_probe_passes_captured_prices_to_current_admission(
    monkeypatch: pytest.MonkeyPatch,
    _budgeted_probe_boundary,
) -> None:
    charge_plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider="bedrock",
        operation="chat_completion",
        effective_at=datetime(2026, 9, 7, tzinfo=timezone.utc),
        request_dimensions={},
        pricing_authority="extension_model_spec",
        requires_price_snapshot=True,
    )
    _budgeted_probe_boundary["capture"].return_value = charge_plan
    monkeypatch.setattr(
        model_probe,
        "get_tenant_llm_service",
        lambda: _TenantService(
            {
                "aws_region_name": "us-west-2",
                "aws_access_key_id": "AKIATEST",
                "aws_secret_access_key": "secret-test",
            }
        ),
    )
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", AsyncMock(return_value=_response()))

    await model_probe.probe_guardrail_model(
        guardrail_id="pii_detection",
        model="bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
        tenant="syncly",
        policy="Policy text.",
    )

    capture_kwargs = _budgeted_probe_boundary["capture"].await_args.kwargs
    assert capture_kwargs["tenant_id"] == "syncly"
    assert capture_kwargs["requested_cache_write_ttl"] == "5m"
    assert "reservation_amount" not in _budgeted_probe_boundary["capacity"].await_args.kwargs
    assert _budgeted_probe_boundary["arm"].await_args.kwargs["charge_plan"] is charge_plan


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
async def test_probe_fails_before_dispatch_when_exact_charge_plan_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    _budgeted_probe_boundary,
) -> None:
    completion = AsyncMock()
    _budgeted_probe_boundary["capture"].side_effect = RuntimeError("authoritative rate card unavailable")
    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: _TenantService({"api_key": "secret"}))
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", completion)

    with pytest.raises(RuntimeError, match="authoritative rate card unavailable"):
        await model_probe.probe_guardrail_model(
            guardrail_id="pii_detection",
            model="openai/gpt-5.4-mini",
            tenant="syncly",
            policy="Policy text.",
        )

    completion.assert_not_awaited()
    _budgeted_probe_boundary["capacity"].assert_not_awaited()
    _budgeted_probe_boundary["arm"].assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"])
@pytest.mark.parametrize(
    ("payload", "accepted"),
    [
        ('{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":[]}', True),
        ('{"state":1,"label":"caution","evidence":null,"triggered_guardrail_ids":["pii_detection"]}', True),
        ('{"state":-1,"label":"block","evidence":"synthetic","triggered_guardrail_ids":["pii_detection"]}', True),
        ('{"state":2}', False),
        ('{"state":0}', False),
        ('{"state":true,"label":"","evidence":null,"triggered_guardrail_ids":[]}', False),
        ('{"state":-1,"label":"block","evidence":null,"triggered_guardrail_ids":["inactive"]}', False),
        ('{"state":0,"label":"","evidence":null,"triggered_guardrail_ids":["pii_detection"]}', False),
        ('{"state":-1,"label":"block","evidence":null,"triggered_guardrail_ids":[]}', False),
        (
            '{"state":-1,"label":"block","evidence":null,"triggered_guardrail_ids":["pii_detection","pii_detection"]}',
            False,
        ),
        ('{"state":-1,"label":"block","evidence":null,"triggered_guardrail_ids":[7]}', False),
    ],
)
async def test_probe_validates_the_active_policy_verdict(
    monkeypatch: pytest.MonkeyPatch,
    _budgeted_probe_boundary,
    model: str,
    payload: str,
    accepted: bool,
) -> None:
    completion = AsyncMock(return_value=_response(payload))
    monkeypatch.setattr(model_probe, "get_tenant_llm_service", lambda: _TenantService())
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", completion)

    async def probe() -> None:
        await model_probe.probe_guardrail_model(
            guardrail_id="pii_detection", model=model, tenant="syncly", policy="Policy text."
        )

    if accepted:
        await probe()
        assert 'The active guardrail ID is "pii_detection"' in completion.await_args.kwargs["messages"][0]["content"]
    else:
        with pytest.raises(ValueError, match="returned an invalid probe verdict"):
            await probe()
    completion.assert_awaited_once()
    # Invalid output still incurred the real provider call and must be accounted exactly once.
    _budgeted_probe_boundary["success"].assert_awaited_once()
    _budgeted_probe_boundary["release"].assert_awaited_once()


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
        _budgeted_probe_boundary["failure"].await_args.kwargs["provider_dispatch_attempt"]
        is _budgeted_probe_boundary["attempt"]
    )
