"""The tenant Default model and the model waterfall against a real tenant database."""

from __future__ import annotations

import pytest

from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import chat_model_waterfall
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService, resolved_agent_llm_config
from tests.fixtures.tenant_model_policy import clear_default_council_models, use_platform_provider_keys

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ADMIN = "tenant-default-model-test"
_DEFAULT = "openai/gpt-5.4"
_CHEAP = "openai/gpt-5.4-mini"
_NO_JSON_SCHEMA = "openrouter/poolside/laguna-s-2.1"


@pytest.fixture(autouse=True)
def _platform_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "OPENROUTER_API_KEY")


async def _enable(service: TenantLLMService, tenant: str, *models: str) -> None:
    await clear_default_council_models(tenant)
    await service.set_model_availability(tenant, disabled_providers=[], enabled_models=list(models), updated_by=_ADMIN)


async def test_default_model_persists_and_leads_the_waterfall(processing_tenant: str) -> None:
    service = TenantLLMService()
    await _enable(service, processing_tenant, _DEFAULT, _CHEAP)

    assert await service.set_default_model(processing_tenant, _DEFAULT, updated_by=_ADMIN) == _DEFAULT
    policy = await service.get_model_policy(processing_tenant)
    assert policy.default_model == _DEFAULT

    resolved = await service.resolve_model(processing_tenant, None, task="integration call")
    assert resolved.model == _DEFAULT

    # An explicit choice outranks the Default model.
    explicit = await service.resolve_model(processing_tenant, _CHEAP, task="integration call")
    assert explicit.model == _CHEAP


async def test_cleared_default_model_falls_to_the_cheapest_capable_model(processing_tenant: str) -> None:
    service = TenantLLMService()
    await _enable(service, processing_tenant, _DEFAULT, _CHEAP)
    await service.set_default_model(processing_tenant, _DEFAULT, updated_by=_ADMIN)

    assert await service.set_default_model(processing_tenant, None, updated_by=_ADMIN) is None
    policy = await service.get_model_policy(processing_tenant)
    assert policy.default_model is None

    resolved = await service.resolve_model(processing_tenant, None, task="integration call")
    assert resolved.model == chat_model_waterfall(policy, ())[0]
    assert resolved.model == _CHEAP


async def test_default_model_must_be_an_enabled_chat_model(processing_tenant: str) -> None:
    service = TenantLLMService()
    await _enable(service, processing_tenant, _CHEAP)

    with pytest.raises(ValueError, match="not available in this tenant"):
        await service.set_default_model(processing_tenant, _DEFAULT, updated_by=_ADMIN)
    with pytest.raises(ValueError, match="Unsupported default model"):
        await service.set_default_model(processing_tenant, "openai/text-embedding-3-small", updated_by=_ADMIN)
    assert (await service.get_model_policy(processing_tenant)).default_model is None


async def test_disabled_default_model_is_skipped_and_missing_capability_fails_loudly(processing_tenant: str) -> None:
    service = TenantLLMService()
    await _enable(service, processing_tenant, _DEFAULT, _CHEAP)
    await service.set_default_model(processing_tenant, _DEFAULT, updated_by=_ADMIN)
    await _enable(service, processing_tenant, _CHEAP)

    resolved = await service.resolve_model(processing_tenant, None, task="integration call")
    assert resolved.model == _CHEAP

    await _enable(service, processing_tenant, _NO_JSON_SCHEMA)
    with pytest.raises(TenantModelPolicyError, match="No chat model can run the summary task"):
        await service.resolve_model(processing_tenant, None, task="the summary task", require_json_schema=True)


async def test_resolved_agent_llm_config_reports_the_values_a_turn_uses(processing_tenant: str) -> None:
    service = TenantLLMService()
    await _enable(service, processing_tenant, _DEFAULT, _CHEAP)
    await service.set_default_model(processing_tenant, _DEFAULT, updated_by=_ADMIN)
    policy = await service.get_model_policy(processing_tenant)

    unset = resolved_agent_llm_config(policy, {})
    assert unset["model"] == _DEFAULT
    assert unset["temperature"] == get_model_spec(_DEFAULT).default_temperature
    assert unset["max_tokens"] == 128_000
    assert unset["reasoning"] is not None

    chosen = resolved_agent_llm_config(policy, {"model": _CHEAP, "max_tokens": 2048})
    assert chosen["model"] == _CHEAP
    assert chosen["max_tokens"] == 2048

    # A catalog maximum near the window reports the limit the turn sends: half the 90% compaction limit.
    assert resolved_agent_llm_config(policy, {"model": _CHEAP})["max_tokens"] == 122_400

    # A stored model the tenant disabled resolves like the turn does: down the waterfall.
    await _enable(service, processing_tenant, _DEFAULT)
    disabled = resolved_agent_llm_config(await service.get_model_policy(processing_tenant), {"model": _CHEAP})
    assert disabled["model"] == _DEFAULT


async def test_pdf_default_rechecks_availability_and_preserves_prior_choice(processing_tenant: str) -> None:
    service = TenantLLMService()
    await _enable(service, processing_tenant, _CHEAP)
    assert await service.get_pdf_vision_model(processing_tenant) == "auto"
    await service.set_pdf_vision_model(processing_tenant, "native-only", _ADMIN)
    with pytest.raises(ValueError, match="no longer enabled"):
        await service.set_pdf_vision_model(processing_tenant, _DEFAULT, _ADMIN)
    assert await service.get_pdf_vision_model(processing_tenant) == "native-only"
    await service.set_pdf_vision_model(processing_tenant, _CHEAP, _ADMIN)
    assert await service.get_pdf_vision_model(processing_tenant) == _CHEAP
