from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import settings as config_settings
from framework.billing import dispatch_admission, provider_usage_pricing
from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.extensions import ExtensionModelPricingSource, register_platform_model_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.llm.model_registry import ModelSpec
from framework.llm.providers import litellm_transport

_MODEL = "bedrock/us.anthropic.claude-sonnet-4-6"


@pytest.fixture(autouse=True)
def restore_extensions():
    snapshot = extension_contribution_registry.snapshot()
    yield
    extension_contribution_registry.restore(snapshot)


def _register_priced_model() -> None:
    register_platform_model_policy(
        "fabrikam-bedrock",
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
                source_artifact="fabrikam/model_policy.py@pricing-2026-08-01",
                effective_at=datetime(2026, 8, 1, tzinfo=UTC),
                source_version="fabrikam-bedrock-2026-08-01",
            )
        },
    )


def _credentials():
    return SimpleNamespace(
        params={"aws_region_name": "us-west-2"},
        billing_scope_id="scope-fabrikam",
        credential_version_id="credential-fabrikam",
        billing_scope_kind="platform",
        pricing_authorization="standard_list",
    )


async def test_extension_pricing_is_primary_and_requires_exact_positive_access(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    discovery = AsyncMock(return_value=frozenset({_MODEL}))
    monkeypatch.setattr(
        "framework.billing.provider_charge_plan.get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=discovery),
    )

    card_lookup = AsyncMock(side_effect=AssertionError("Pricing database read"))
    monkeypatch.setattr("sqlalchemy.ext.asyncio.create_async_engine", card_lookup)

    plan = await litellm_service.capture_provider_charge_plan(
        tenant_id="tenant-fabrikam",
        model=_MODEL,
        operation="chat_completion",
        credentials=_credentials(),
        effective_at=datetime(2026, 9, 5, tzinfo=UTC),
        request_dimensions={"service_tier": "default", "source_region": "us-west-2"},
    )

    assert plan.pricing_authority == "extension_model_spec"
    assert plan.rate_card is not None
    assert plan.rate_card_id == f"extension-model-spec:{plan.extension_pricing_digest}"
    assert plan.rate_card.source.startswith("extension_model_spec:fabrikam-bedrock:")
    assert {entry.model for entry in plan.rate_card.entries} == {_MODEL}
    discovery.assert_awaited_once_with(
        "tenant-fabrikam",
        model_ids=[_MODEL],
        credential_mode="platform",
        resolved_credentials=_credentials(),
    )
    card_lookup.assert_not_awaited()


async def test_extension_pricing_fails_closed_when_exact_access_is_unknown(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(
        "framework.billing.provider_charge_plan.get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset())),
    )

    with pytest.raises(litellm_service.LLMUsageAccountingError, match="not active or visible"):
        await litellm_service.capture_provider_charge_plan(
            tenant_id="tenant-fabrikam",
            model=_MODEL,
            operation="chat_completion",
            credentials=_credentials(),
            effective_at=datetime(2026, 9, 5, tzinfo=UTC),
            request_dimensions={"service_tier": "default"},
        )


async def test_extension_pricing_accepts_legacy_scope_bound_credentials(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(
        "framework.billing.provider_charge_plan.get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset({_MODEL}))),
    )
    credentials = _credentials()
    credentials.pricing_authorization = "scope_bound"
    plan = await litellm_service.capture_provider_charge_plan(
        tenant_id="tenant-fabrikam",
        model=_MODEL,
        operation="chat_completion",
        credentials=credentials,
        effective_at=datetime(2026, 9, 5, tzinfo=UTC),
        request_dimensions={"service_tier": "default"},
    )
    assert plan.pricing_authority == "extension_model_spec"
    assert credentials.pricing_authorization == "scope_bound"


async def test_registered_pricing_digest_rejects_later_schedule_mutation(monkeypatch) -> None:
    from framework.llm import litellm_service, model_registry

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(
        "framework.billing.provider_charge_plan.get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset({_MODEL}))),
    )
    spec = model_registry.get_code_model_spec(_MODEL)
    assert spec.cost_per_1k_tokens is not None
    spec.cost_per_1k_tokens["input"] = Decimal("99")

    with pytest.raises(litellm_service.ModelPricingMissingError):
        await litellm_service.capture_provider_charge_plan(
            tenant_id="tenant-fabrikam",
            model=_MODEL,
            operation="chat_completion",
            credentials=_credentials(),
            effective_at=datetime(2026, 9, 5, tzinfo=UTC),
            request_dimensions={"service_tier": "default"},
        )


async def test_catalog_readiness_uses_the_same_explicit_extension_authority(monkeypatch) -> None:
    from framework.services.tenant_llm_service import TenantLLMService

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    service = TenantLLMService()
    service.resolve_litellm_credentials = AsyncMock(return_value=_credentials())  # type: ignore[method-assign]

    details = await service.resolve_model_pricing_details(
        "tenant-fabrikam",
        [_MODEL],
        credential_mode="platform",
    )

    assert details[_MODEL].priceable is True
    assert details[_MODEL].rate_card_id is not None
    assert details[_MODEL].rate_card_id.startswith("extension-model-spec:")
    assert details[_MODEL].rate_card_source is not None
    assert details[_MODEL].rate_card_source.startswith("extension_model_spec:fabrikam-bedrock:")
    service.resolve_litellm_credentials.assert_not_awaited()


async def test_catalog_readiness_ignores_legacy_scope_marker(monkeypatch) -> None:
    from framework.services.tenant_llm_service import TenantLLMService

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    credentials = _credentials()
    credentials.pricing_authorization = "scope_bound"
    service = TenantLLMService()
    service.resolve_litellm_credentials = AsyncMock(return_value=credentials)  # type: ignore[method-assign]

    details = await service.resolve_model_pricing_details(
        "tenant-fabrikam",
        [_MODEL],
        credential_mode="platform",
    )

    assert details[_MODEL].priceable is True
    service.resolve_litellm_credentials.assert_not_awaited()


async def test_extension_priced_dispatch_builds_matching_snapshot_before_dispatchable(monkeypatch) -> None:
    from framework.budget.context import BudgetContext, BudgetSubject
    from framework.llm import litellm_service
    from framework.observability.usage_context import LLMUsageContext

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(
        "framework.billing.provider_charge_plan.get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset({_MODEL}))),
    )
    plan = await litellm_service.capture_provider_charge_plan(
        tenant_id="tenant-fabrikam",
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
            tenant_id="tenant-fabrikam",
            usage_event_key="event-1",
            price_snapshot=AttemptPriceSnapshot.from_payload(snapshot),
        )

    mark = AsyncMock(return_value=True)
    monkeypatch.setattr(dispatch_admission, "arm_provider_dispatch_attempt", arm)
    monkeypatch.setattr("framework.budget.funder_admission.admit_prepared_attempt", mark)
    monkeypatch.setattr("framework.budget.funder_runtime.runtime_authority", lambda: object())
    monkeypatch.setattr("framework.budget.funder_first_use.ensure_runtime_fence", AsyncMock(return_value=object()))
    monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
    subject = BudgetSubject(provider="fabrikam", subject_type="tenant", subject_id="tenant-fabrikam")

    attempt = await litellm_service.arm_provider_dispatch_accounting(
        tenant_id="tenant-fabrikam",
        model=_MODEL,
        usage_event_key="event-1",
        charge_plan=plan,
        request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 100},
        context=LLMUsageContext(
            budget_context=BudgetContext(provider="fabrikam", attribution_subject=subject, funder_subject=subject)
        ),
    )

    assert attempt is not None and attempt.price_snapshot is not None
    assert attempt.price_snapshot.model_name == _MODEL
    assert attempt.price_snapshot.conservative is False
    # Input is bounded at the priciest input-side meter: the card's 1h cache write (2x input).
    assert attempt.price_snapshot.ceiling_usd == Decimal("0.0075")
    assert attempt.price_snapshot.source_reference == plan.rate_card_id
    assert attempt.price_snapshot.source_version == "fabrikam-bedrock-2026-08-01"
    assert attempt.price_snapshot.digest
    mark.assert_awaited_once()
    assert mark.await_args.args[2] is attempt


async def test_success_pricing_uses_captured_schedule_after_registry_becomes_unavailable(monkeypatch) -> None:
    from framework.llm import litellm_service

    _register_priced_model()
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql+asyncpg://control")
    monkeypatch.setattr(
        "framework.billing.provider_charge_plan.get_tenant_llm_service",
        lambda: SimpleNamespace(get_bedrock_accessible_model_ids=AsyncMock(return_value=frozenset({_MODEL}))),
    )
    plan = await litellm_service.capture_provider_charge_plan(
        tenant_id="tenant-fabrikam",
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

    breakdown, estimated = provider_usage_pricing.cost_breakdown_for_exact_model(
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


async def test_future_extension_schedule_is_unavailable_in_listing_and_dispatch(monkeypatch) -> None:
    from dataclasses import replace

    from framework.billing import extension_model_pricing_authority as authority
    from framework.llm import litellm_service
    from framework.services.tenant_llm_service import TenantLLMService

    _register_priced_model()
    provenance = authority.get_extension_model_pricing_provenance(_MODEL)
    future = replace(provenance, effective_at=datetime(2099, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(authority, "get_extension_model_pricing_provenance", lambda _model: future)
    details = await TenantLLMService().resolve_model_pricing_details(
        "tenant-fabrikam", [_MODEL], credential_mode="platform"
    )
    assert details[_MODEL].priceable is False
    with pytest.raises(litellm_service.ModelPricingMissingError):
        await litellm_service.capture_provider_charge_plan(
            tenant_id="tenant-fabrikam",
            model=_MODEL,
            operation="chat_completion",
            credentials=_credentials(),
            effective_at=datetime(2026, 9, 5, tzinfo=UTC),
        )
