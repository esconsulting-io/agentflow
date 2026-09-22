from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import settings as config_settings
from framework.billing.bedrock_price_list import AWS_BEDROCK_RATE_CARD_SOURCE
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from framework.extensions import ExtensionModelPricingSource, register_extension_platform_model_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.llm.model_registry import ModelSpec

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_MODEL = "bedrock/us.anthropic.claude-sonnet-4-6"


@pytest.fixture(autouse=True)
def restore_extensions():
    snapshot = extension_contribution_registry.snapshot()
    yield
    extension_contribution_registry.restore(snapshot)


def _register_priced_model() -> None:
    register_extension_platform_model_policy(
        "xplor-bedrock",
        model_specs={
            _MODEL: ModelSpec(
                name="Claude Sonnet 4.6",
                context_window=1_000_000,
                provider="bedrock",
                cost_per_1k_tokens={
                    "input": Decimal("0.003"),
                    "output": Decimal("0.015"),
                    "cached": Decimal("0.0003"),
                    "cache_write": Decimal("0.00375"),
                },
                max_tokens=64_000,
                supports_tools=True,
                supports_prompt_caching=True,
                supported_prompt_cache_ttls=frozenset({"5m", "1h"}),
                supported_sampling_params=frozenset(),
                released_at="2026-01-01",
            )
        },
        platform_model_replacements={},
        production_model_pricing={
            _MODEL: ExtensionModelPricingSource(
                source_artifact="xplor/model_policy.py@pricing-2026-08-01",
                effective_at=datetime(2026, 8, 1, tzinfo=UTC),
                source_version="xplor-bedrock-2026-08-01",
            )
        },
    )


def _credentials():
    return SimpleNamespace(
        params={"aws_region_name": "us-west-2"},
        billing_scope_id="scope-xplor",
        credential_version_id="credential-xplor",
        billing_scope_kind="platform",
        pricing_authorization="standard_list",
    )


def _legacy_card() -> ProviderRateCard:
    dimensions = {
        "service_tier": "default",
        "source_region": "us-west-2",
        "routing_type": "geo",
        "long_context_tier": "standard",
    }
    entries = [
        ProviderRateEntry(
            model="bedrock/anthropic.claude-sonnet-4-6",
            operation="chat_completion",
            meter=meter,
            unit="token",
            unit_size=Decimal("1000000"),
            unit_price=price,
            dimensions=dimensions,
        )
        for meter, price in (
            ("input_tokens", Decimal("3.30")),
            ("output_tokens", Decimal("16.50")),
            ("cached_input_tokens", Decimal("0.33")),
        )
    ]
    entries.extend(
        ProviderRateEntry(
            model="bedrock/anthropic.claude-sonnet-4-6",
            operation="chat_completion",
            meter="cache_write_input_tokens",
            unit="token",
            unit_size=Decimal("1000000"),
            unit_price=price,
            dimensions={**dimensions, "cache_ttl": ttl},
        )
        for ttl, price in (("5m", Decimal("4.125")), ("1h", Decimal("6.60")))
    )
    return ProviderRateCard(
        rate_card_id="provider-rate-card:xplor:legacy",
        billing_scope_id="scope-xplor",
        provider="bedrock",
        source=AWS_BEDROCK_RATE_CARD_SOURCE,
        source_version=(
            "AmazonBedrockFoundationModels@2026-08-22T00:00:00Z;"
            "pricing-page-extended-access@2025-12-01;sha256:0123456789abcdef01234567"
        ),
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=UTC),
        entries=tuple(entries),
    )


async def test_extension_pricing_is_primary_and_requires_exact_positive_access(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "extension_primary")
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-xplor")
    discovery = AsyncMock(return_value=frozenset({_MODEL}))
    monkeypatch.setattr(
        litellm_service,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=discovery),
    )
    card_lookup = AsyncMock()
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", card_lookup)

    plan = await litellm_service.capture_provider_charge_plan(
        tenant_id="tenant-xplor",
        model=_MODEL,
        operation="chat_completion",
        credentials=_credentials(),
        effective_at=datetime(2026, 9, 5, tzinfo=UTC),
        request_dimensions={"service_tier": "default", "source_region": "us-west-2"},
    )

    assert plan.pricing_authority == "extension_model_spec"
    assert plan.rate_card is not None
    assert plan.rate_card_id == f"extension-model-spec:{plan.extension_pricing_digest}"
    assert plan.rate_card.source.startswith("extension_model_spec:xplor-bedrock:")
    assert {entry.model for entry in plan.rate_card.entries} == {_MODEL}
    discovery.assert_awaited_once_with(
        "tenant-xplor",
        model_ids=[_MODEL],
        credential_mode="platform",
        resolved_credentials=_credentials(),
    )
    card_lookup.assert_not_awaited()


async def test_extension_pricing_fails_closed_when_exact_access_is_unknown(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "extension_primary")
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-xplor")
    monkeypatch.setattr(
        litellm_service,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset())),
    )

    with pytest.raises(litellm_service.LLMUsageAccountingError, match="not active or visible"):
        await litellm_service.capture_provider_charge_plan(
            tenant_id="tenant-xplor",
            model=_MODEL,
            operation="chat_completion",
            credentials=_credentials(),
            effective_at=datetime(2026, 9, 5, tzinfo=UTC),
            request_dimensions={"service_tier": "default"},
        )


async def test_extension_pricing_rejects_scope_bound_credentials(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "extension_primary")
    credentials = _credentials()
    credentials.pricing_authorization = "scope_bound"

    with pytest.raises(litellm_service.LLMUsageAccountingError, match="standard-list authorization"):
        await litellm_service.capture_provider_charge_plan(
            tenant_id="tenant-xplor",
            model=_MODEL,
            operation="chat_completion",
            credentials=credentials,
            effective_at=datetime(2026, 9, 5, tzinfo=UTC),
            request_dimensions={"service_tier": "default"},
        )


async def test_registered_pricing_digest_rejects_later_schedule_mutation(monkeypatch) -> None:
    from framework.llm import litellm_service, model_registry

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "extension_primary")
    monkeypatch.setattr(
        litellm_service,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset({_MODEL}))),
    )
    spec = model_registry.get_code_model_spec(_MODEL)
    assert spec.cost_per_1k_tokens is not None
    spec.cost_per_1k_tokens["input"] = Decimal("99")

    with pytest.raises(litellm_service.ModelPricingMissingError):
        await litellm_service.capture_provider_charge_plan(
            tenant_id="tenant-xplor",
            model=_MODEL,
            operation="chat_completion",
            credentials=_credentials(),
            effective_at=datetime(2026, 9, 5, tzinfo=UTC),
            request_dimensions={"service_tier": "default"},
        )


async def test_operator_rollback_selects_legacy_card_after_exact_entitlement_probe(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "legacy_rate_card")
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-xplor")
    discovery = AsyncMock(return_value=frozenset({_MODEL}))
    monkeypatch.setattr(
        litellm_service,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=discovery),
    )
    legacy = _legacy_card()
    card_lookup = AsyncMock(return_value=legacy)
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", card_lookup)

    plan = await litellm_service.capture_provider_charge_plan(
        tenant_id="tenant-xplor",
        model=_MODEL,
        operation="chat_completion",
        credentials=_credentials(),
        effective_at=datetime(2026, 9, 5, tzinfo=UTC),
        request_dimensions={
            "service_tier": "default",
            "source_region": "us-west-2",
            "routing_type": "geo",
        },
    )

    assert plan.pricing_authority == "provider_rate_card"
    assert plan.rate_card is legacy
    assert plan.requires_price_snapshot is True
    discovery.assert_awaited_once_with(
        "tenant-xplor",
        model_ids=[_MODEL],
        credential_mode="platform",
        resolved_credentials=_credentials(),
    )
    card_lookup.assert_awaited_once()


async def test_catalog_readiness_uses_the_same_explicit_extension_authority(monkeypatch) -> None:
    from framework.services.tenant_llm_service import TenantLLMService

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "extension_primary")
    service = TenantLLMService()
    service.resolve_litellm_credentials = AsyncMock(return_value=_credentials())  # type: ignore[method-assign]

    details = await service.resolve_model_pricing_details(
        "tenant-xplor",
        [_MODEL],
        credential_mode="platform",
    )

    assert details[_MODEL].priceable is True
    assert details[_MODEL].rate_card_id is not None
    assert details[_MODEL].rate_card_id.startswith("extension-model-spec:")
    assert details[_MODEL].rate_card_source is not None
    assert details[_MODEL].rate_card_source.startswith("extension_model_spec:xplor-bedrock:")
    service.resolve_litellm_credentials.assert_awaited_once_with("tenant-xplor", _MODEL, credential_mode="platform")


async def test_catalog_readiness_rejects_scope_bound_extension_pricing(monkeypatch) -> None:
    from framework.services.tenant_llm_service import TenantLLMService

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "extension_primary")
    credentials = _credentials()
    credentials.pricing_authorization = "scope_bound"
    service = TenantLLMService()
    service.resolve_litellm_credentials = AsyncMock(return_value=credentials)  # type: ignore[method-assign]

    details = await service.resolve_model_pricing_details(
        "tenant-xplor",
        [_MODEL],
        credential_mode="platform",
    )

    assert details[_MODEL].priceable is False
    assert "not authorized" in (details[_MODEL].unavailable_reason or "")


async def test_extension_priced_dispatch_builds_matching_snapshot_before_dispatchable(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "extension_primary")
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-xplor")
    monkeypatch.setattr(
        litellm_service,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset({_MODEL}))),
    )
    plan = await litellm_service.capture_provider_charge_plan(
        tenant_id="tenant-xplor",
        model=_MODEL,
        operation="chat_completion",
        credentials=_credentials(),
        effective_at=datetime(2026, 9, 5, tzinfo=UTC),
        request_dimensions={"service_tier": "default"},
    )
    captured: dict[str, object] = {}

    async def arm(**kwargs):
        captured.update(kwargs)
        snapshot = kwargs["dispatch_evidence"]["price_snapshot"]
        return ProviderDispatchAttempt(
            attempt_id="attempt-1",
            tenant_id="tenant-xplor",
            usage_event_key="event-1",
            price_snapshot=litellm_service.AttemptPriceSnapshot.from_payload(snapshot),
        )

    mark = AsyncMock()
    monkeypatch.setattr(litellm_service, "arm_provider_dispatch_attempt", arm)
    monkeypatch.setattr("framework.budget.funder_admission.claim_unenforced_attempt", mark)
    monkeypatch.setattr(config_settings, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", False)
    monkeypatch.setattr("framework.budget.funder_runtime.recover_runtime_authority", AsyncMock(return_value=None))
    reservations = litellm_service._BudgetReservationBundle()

    attempt = await litellm_service.arm_provider_dispatch_accounting(
        tenant_id="tenant-xplor",
        model=_MODEL,
        usage_event_key="event-1",
        budget_reservations=reservations,
        charge_plan=plan,
    )

    assert attempt is not None and attempt.price_snapshot is not None
    assert attempt.price_snapshot.model_name == _MODEL
    assert attempt.price_snapshot.conservative is False
    assert attempt.price_snapshot.ceiling_usd == Decimal(0)
    assert attempt.price_snapshot.source_reference == plan.rate_card_id
    assert attempt.price_snapshot.source_version == "xplor-bedrock-2026-08-01"
    assert attempt.price_snapshot.digest
    mark.assert_awaited_once()
    assert mark.await_args.args[1] is attempt


async def test_success_pricing_uses_captured_schedule_after_registry_becomes_unavailable(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(config_settings, "AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "extension_primary")
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-xplor")
    monkeypatch.setattr(
        litellm_service,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset({_MODEL}))),
    )
    plan = await litellm_service.capture_provider_charge_plan(
        tenant_id="tenant-xplor",
        model=_MODEL,
        operation="chat_completion",
        credentials=_credentials(),
        effective_at=datetime(2026, 9, 5, tzinfo=UTC),
        request_dimensions={"service_tier": "default"},
    )
    monkeypatch.setattr(
        litellm_service,
        "get_model_spec",
        lambda _model: (_ for _ in ()).throw(AssertionError("settlement reread the extension registry")),
    )

    breakdown, estimated = litellm_service._cost_breakdown_for_exact_model(
        model_name=_MODEL,
        requested_model_name=_MODEL,
        input_tokens=1000,
        output_tokens=10,
        cached_tokens=0,
        cache_write_tokens=0,
        service_tier="default",
        charge_plan=plan,
    )

    assert estimated is False
    assert breakdown is not None
    assert breakdown["total_cost_usd"] == Decimal("0.00315")
    assert breakdown["execution_charge"].source_reference == plan.rate_card_id


def test_bedrock_extension_pricing_mode_rejects_invalid_values(monkeypatch) -> None:
    monkeypatch.setenv("AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE", "prefer-whatever-works")

    with pytest.raises(ValueError, match="must be exactly extension_primary or legacy_rate_card"):
        config_settings._bedrock_extension_pricing_mode_env()
