"""Automatic image policy must pin only an enabled, credential-accessible vision model."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from framework.knowledge.sources.image_text import PdfRegionImageTextConfig, default_file_image_text_config
from framework.llm import provider_model_access
from framework.llm.provider_model_access import ProviderModelAccess
from framework.services import tenant_llm_service
from framework.services.tenant_llm_service import SUPPORTED_PROVIDER_IDS, TenantModelPolicy, TenantModelPolicyError

OPENAI = "openai/gpt-5.4-mini"
ANTHROPIC = "anthropic/claude-sonnet-4-6"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["byo", "platform"])
@pytest.mark.parametrize("openai_access", [False, None, True])
async def test_default_pins_verified_vision_model_from_exact_tenant_scope(monkeypatch, mode, openai_access):
    policy = TenantModelPolicy(
        mode=mode,
        configured_providers=frozenset({"openai", "anthropic"}),
        allowed_models=frozenset({OPENAI, ANTHROPIC}),
        enabled_models=frozenset({OPENAI, ANTHROPIC}),
    )
    service = SimpleNamespace(get_model_policy=AsyncMock(return_value=policy))
    probe = AsyncMock(
        return_value={
            OPENAI: ProviderModelAccess(accessible=openai_access),
            ANTHROPIC: ProviderModelAccess(accessible=True),
        }
    )
    monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: service)
    monkeypatch.setattr(provider_model_access, "resolve_provider_model_access", probe)
    result = await default_file_image_text_config("tenant-without-openai")
    assert result.model == (OPENAI if openai_access is True else ANTHROPIC)
    assert result.model_dump()["model"] == result.model
    assert probe.await_count == 1
    assert set(probe.await_args.kwargs["model_ids"]) == {OPENAI, ANTHROPIC}
    assert probe.await_args.kwargs["tenant_id"] == "tenant-without-openai"
    assert probe.await_args.kwargs["credential_mode"] == mode


@pytest.mark.asyncio
async def test_disabled_model_is_not_probed_and_unknown_access_cannot_be_default(monkeypatch):
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"openai", "anthropic"}),
        allowed_models=frozenset({OPENAI, ANTHROPIC}),
        enabled_models=frozenset({OPENAI, ANTHROPIC}),
        disabled_models=frozenset({OPENAI}),
    )
    service = SimpleNamespace(get_model_policy=AsyncMock(return_value=policy))
    probe = AsyncMock(return_value={ANTHROPIC: ProviderModelAccess(accessible=None)})
    monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: service)
    monkeypatch.setattr(provider_model_access, "resolve_provider_model_access", probe)
    with pytest.raises(TenantModelPolicyError, match="No available vision model could be verified"):
        await default_file_image_text_config("tenant-a")
    assert probe.await_args.kwargs["model_ids"] == [ANTHROPIC]


def test_persisted_image_policy_requires_pinned_model():
    with pytest.raises(ValidationError) as exc:
        PdfRegionImageTextConfig()
    assert exc.value.errors()[0]["loc"] == ("model",)
    assert exc.value.errors()[0]["type"] == "missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("accessible", [False, True])
async def test_bedrock_only_tenant_uses_exact_verified_inference_target(monkeypatch, accessible):
    target = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"bedrock"}),
        allowed_models=frozenset({target}),
        enabled_models=frozenset({target}),
    )
    discovery = AsyncMock(return_value=frozenset({target}) if accessible else frozenset())
    service = SimpleNamespace(
        get_model_policy=AsyncMock(return_value=policy), get_bedrock_accessible_model_ids=discovery
    )
    probe = AsyncMock(return_value={target: ProviderModelAccess(accessible=None)})
    monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: service)
    monkeypatch.setattr(provider_model_access, "resolve_provider_model_access", probe)
    if accessible:
        assert (await default_file_image_text_config("bedrock-tenant")).model == target
    else:
        with pytest.raises(TenantModelPolicyError, match="No available vision model could be verified"):
            await default_file_image_text_config("bedrock-tenant")
    assert probe.await_count == 1
    assert probe.await_args.kwargs["model_ids"] == [target]
    assert discovery.await_count == 1
    assert discovery.await_args.kwargs["model_ids"] == [target]
    assert discovery.await_args.kwargs["credential_mode"] == "byo"


@pytest.mark.asyncio
async def test_no_enabled_vision_models_fails_without_provider_io(monkeypatch):
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=SUPPORTED_PROVIDER_IDS,
        allowed_models=frozenset(),
        enabled_models=frozenset(),
    )
    service = SimpleNamespace(get_model_policy=AsyncMock(return_value=policy))
    probe = AsyncMock()
    monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: service)
    monkeypatch.setattr(provider_model_access, "resolve_provider_model_access", probe)
    with pytest.raises(TenantModelPolicyError, match="No available vision model could be verified"):
        await default_file_image_text_config("no-vision-tenant")
    probe.assert_not_awaited()
