"""Reflection judge-model resolution chain.

The resolver is the fix for a latent bug: a tenant that disabled its configured
judge model silently fell through to an arbitrary — possibly non-schema-capable
(broken-verdict) or expensive — model. These tests pin the chain

    agent override -> tenant default -> platform default -> cheapest enabled
    schema-capable chat model

with tenant enablement and strict-JSON-schema capability enforced at every step.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import DEFAULT_REFLECTION_LLM_MODEL
from framework.llm.model_registry import (
    ModelSpec,
    set_catalog_model_specs,
)
from framework.services import tenant_llm_service as tenant_llm_service_module
from framework.services.tenant_llm_service import (
    TenantLLMService,
    TenantModelPolicy,
    TenantModelPolicyError,
    resolve_reflection_model,
)

pytestmark = pytest.mark.unit

# Fully-controlled catalog models so the "cheapest schema-capable" assertion is
# independent of live catalog pricing drift.
_CHEAP_JSON = "openai/example/cheap-json"
_PRICEY_JSON = "openai/example/pricey-json"
_CHEAPEST_NO_JSON = "openai/example/cheapest-no-json"


def _spec(*, input_cost: float, json_schema: bool) -> ModelSpec:
    return ModelSpec(
        "Controlled Reflection Model",
        131072,
        "openai",
        cost_per_1k_tokens={"input": input_cost, "output": input_cost * 2, "cached": 0.0, "cache_write": 0.0},
        supports_tools=True,
        supports_json_schema_response_format=json_schema,
        supported_sampling_params=frozenset(),
        released_at="2026-07-05",
        catalog_source="openai",
    )


@pytest.fixture
def controlled_models():
    set_catalog_model_specs(
        overrides={},
        discovered={
            _CHEAP_JSON: _spec(input_cost=0.00005, json_schema=True),
            _PRICEY_JSON: _spec(input_cost=0.005, json_schema=True),
            # Cheaper than either JSON model, but not schema-capable — must never win.
            _CHEAPEST_NO_JSON: _spec(input_cost=0.00001, json_schema=False),
        },
        snapshot_id="test:reflection-resolution",
    )
    yield


def _policy(*, enabled: set[str], default_reflection_model: str | None = None) -> TenantModelPolicy:
    return TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset(),
        allowed_models=frozenset(),
        enabled_models=frozenset(enabled),
        default_reflection_model=default_reflection_model,
    )


def _patch_policy(monkeypatch: pytest.MonkeyPatch, policy: TenantModelPolicy) -> AsyncMock:
    get_policy = AsyncMock(return_value=policy)
    require_entitlement = AsyncMock(return_value=None)
    monkeypatch.setattr(
        tenant_llm_service_module,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(
            get_model_policy=get_policy,
            _require_provider_model_entitlement=require_entitlement,
        ),
    )
    return get_policy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("invalid_model", "message"),
    [
        ("", "Unsupported reflection model"),
        (" ", "cannot include leading or trailing whitespace"),
        (" openai/gpt-5.4-mini", "cannot include leading or trailing whitespace"),
        ("openai/not-in-the-catalog", "Unsupported reflection model"),
        ("openrouter/poolside/laguna-s-2.1", "must support strict JSON Schema responses"),
        (123, "Unsupported reflection model"),
    ],
)
async def test_tenant_default_rejects_non_exact_model_ids_before_database(invalid_model, message) -> None:
    service = TenantLLMService()

    with pytest.raises(ValueError, match=message):
        await service.set_default_reflection_model("tenant-a", invalid_model, updated_by="test-user")


@pytest.mark.asyncio
async def test_agent_override_wins_when_enabled_and_schema_capable(monkeypatch, controlled_models) -> None:
    _patch_policy(
        monkeypatch,
        _policy(enabled={_CHEAP_JSON, _PRICEY_JSON}, default_reflection_model=_PRICEY_JSON),
    )
    resolved = await resolve_reflection_model("tenant-a", _PRICEY_JSON)
    assert resolved == _PRICEY_JSON


@pytest.mark.asyncio
async def test_tenant_default_used_when_agent_model_disabled(monkeypatch, controlled_models) -> None:
    # Agent's persisted model is not enabled in the tenant; the tenant house
    # default is enabled + schema-capable, so it wins over the platform default.
    _patch_policy(
        monkeypatch,
        _policy(enabled={_CHEAP_JSON, _PRICEY_JSON}, default_reflection_model=_PRICEY_JSON),
    )
    resolved = await resolve_reflection_model("tenant-a", _CHEAPEST_NO_JSON)
    assert resolved == _PRICEY_JSON


@pytest.mark.asyncio
async def test_platform_default_used_when_agent_and_tenant_absent(monkeypatch) -> None:
    # gpt-5.4-mini is enabled and schema-capable, so it wins when there is no
    # usable agent override and no tenant default.
    _patch_policy(monkeypatch, _policy(enabled={DEFAULT_REFLECTION_LLM_MODEL}))
    resolved = await resolve_reflection_model("tenant-a", None)
    assert resolved == DEFAULT_REFLECTION_LLM_MODEL


@pytest.mark.asyncio
async def test_inheriting_agent_null_uses_tenant_default(monkeypatch, controlled_models) -> None:
    # An inheriting agent persists ``reflection_model = None``; resolution skips
    # the null agent value and honours the tenant house default.
    _patch_policy(
        monkeypatch,
        _policy(enabled={_CHEAP_JSON, _PRICEY_JSON}, default_reflection_model=_PRICEY_JSON),
    )
    resolved = await resolve_reflection_model("tenant-a", None)
    assert resolved == _PRICEY_JSON


@pytest.mark.asyncio
async def test_inheriting_agent_null_falls_through_to_cheapest(monkeypatch, controlled_models) -> None:
    # Null agent value, no tenant default, and the platform default is disabled:
    # resolution falls all the way to the cheapest enabled schema-capable model.
    _patch_policy(monkeypatch, _policy(enabled={_CHEAP_JSON, _PRICEY_JSON, _CHEAPEST_NO_JSON}))
    resolved = await resolve_reflection_model("tenant-a", None)
    assert resolved == _CHEAP_JSON


@pytest.mark.asyncio
async def test_cheapest_enabled_schema_capable_when_preferred_disabled(monkeypatch, controlled_models) -> None:
    # Nothing in the preferred chain is usable: the agent model, tenant default,
    # and platform default are all disabled. The cheapest ENABLED schema-capable
    # chat model must win, and the (cheaper) non-schema model must be skipped.
    _patch_policy(
        monkeypatch,
        _policy(enabled={_CHEAP_JSON, _PRICEY_JSON, _CHEAPEST_NO_JSON}),
    )
    resolved = await resolve_reflection_model("tenant-a", "openai/gpt-5.4")
    assert resolved == _CHEAP_JSON


@pytest.mark.asyncio
async def test_raises_when_no_enabled_schema_capable_chat_model(monkeypatch, controlled_models) -> None:
    _patch_policy(monkeypatch, _policy(enabled={_CHEAPEST_NO_JSON}))
    with pytest.raises(TenantModelPolicyError, match="schema-capable"):
        await resolve_reflection_model("tenant-a", "openai/gpt-5.4")


@pytest.mark.asyncio
async def test_non_schema_agent_model_is_skipped_for_next_candidate(monkeypatch, controlled_models) -> None:
    # Agent model is enabled but NOT schema-capable; resolution skips it and uses
    # the tenant default rather than returning a verdict-incapable judge.
    _patch_policy(
        monkeypatch,
        _policy(enabled={_CHEAPEST_NO_JSON, _CHEAP_JSON}, default_reflection_model=_CHEAP_JSON),
    )
    resolved = await resolve_reflection_model("tenant-a", _CHEAPEST_NO_JSON)
    assert resolved == _CHEAP_JSON


@pytest.mark.asyncio
async def test_no_tenant_returns_agent_model_when_schema_capable() -> None:
    resolved = await resolve_reflection_model(None, "openai/gpt-5.4")
    assert resolved == "openai/gpt-5.4"


@pytest.mark.asyncio
async def test_no_tenant_rejects_non_schema_capable_model(controlled_models) -> None:
    with pytest.raises(TenantModelPolicyError, match="JSON-schema"):
        await resolve_reflection_model(None, _CHEAPEST_NO_JSON)
