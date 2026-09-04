"""Provider entitlement is part of the one dispatchability verdict.

The provider already knows which models a credential can reach, and it used to
answer that question on every ``/models`` listing -- so a model the
provider excludes stayed in the picker and failed as a raw 404 after dispatch.
Folding the probe into `resolve_model_dispatch_availability` and the resolve
gate makes both surfaces agree, and makes the failure actionable before spend.

The direction of that fold depends on the surface: broad configuration views
retain unknown state, while execution-qualified catalogs fail closed until a
supported provider returns positive access. Dispatch itself performs no
provider round trip and enforces any definitive cached exclusion.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from framework.llm.model_catalog import CatalogSnapshot, get_model_catalog_service
from framework.llm.provider_model_access import (
    ProviderModelAccess,
    _provider_model_access_cache,
    _provider_model_access_inflight,
    remember_provider_model_access,
    resolve_provider_model_access,
)
from framework.services.agent_chat_error_classifier import _source_for_category, classify_agent_chat_error
from framework.services.tenant_llm_service import (
    ResolvedLiteLLMCredentials,
    ResolvedModelPricing,
    ResolvedTenantModel,
    TenantLLMService,
    TenantModelPolicy,
    TenantModelPolicyError,
    resolve_model_dispatch_availability,
)

_MODEL = "openai/gpt-5.4-mini"
_ANTHROPIC_MODEL = "anthropic/claude-sonnet-4-20250514"
_BEDROCK_PROFILE = "bedrock/us.anthropic.claude-sonnet-4-6"


def _credentials(version: str = "credential-v1") -> ResolvedLiteLLMCredentials:
    return ResolvedLiteLLMCredentials(
        params={"api_key": "test-provider-key"},
        billing_scope_id="test-scope",
        credential_version_id=version,
        billing_scope_kind="byo",
    )


@pytest.fixture(autouse=True)
def _clear_provider_model_access_state() -> None:
    _provider_model_access_cache.clear()
    _provider_model_access_inflight.clear()
    yield
    _provider_model_access_cache.clear()
    _provider_model_access_inflight.clear()


def _priceable() -> ResolvedModelPricing:
    return ResolvedModelPricing(priceable=True, rate_card_id="prc_openai_1")


def test_definitive_provider_exclusion_hides_a_priceable_model() -> None:
    availability = resolve_model_dispatch_availability(
        _MODEL,
        pricing=_priceable(),
        credential_mode="byo",
        provider_access=ProviderModelAccess(accessible=False, reason=None),
    )

    assert availability.available is False
    assert availability.pricing_mode == "unavailable"
    assert availability.reason is not None
    assert "openai" in availability.reason
    assert "gpt-5.4-mini" in availability.reason


@pytest.mark.parametrize(
    "provider_access",
    [
        None,
        ProviderModelAccess(accessible=None),
        ProviderModelAccess(accessible=True),
    ],
    ids=["no-probe", "probe-failed", "probe-listed"],
)
def test_an_unknown_probe_leaves_availability_exactly_as_it_was(
    provider_access: ProviderModelAccess | None,
) -> None:
    baseline = resolve_model_dispatch_availability(
        _MODEL,
        pricing=_priceable(),
        credential_mode="byo",
    )
    with_probe = resolve_model_dispatch_availability(
        _MODEL,
        pricing=_priceable(),
        credential_mode="byo",
        provider_access=provider_access,
    )

    assert with_probe == baseline
    assert with_probe.available is True


def test_execution_catalog_fails_closed_when_supported_provider_access_is_unknown() -> None:
    availability = resolve_model_dispatch_availability(
        _MODEL,
        pricing=_priceable(),
        credential_mode="byo",
        provider_access=ProviderModelAccess(accessible=None, reason="probe timed out"),
        require_provider_access=True,
    )

    assert availability.available is False
    assert availability.pricing_mode == "unavailable"
    assert availability.reason == "probe timed out"


@pytest.mark.asyncio
async def test_dispatch_is_refused_before_the_provider_call_when_the_probe_excludes_the_model() -> None:
    service = TenantLLMService()
    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch(
            "framework.llm.provider_model_access._fetch_provider_model_ids",
            new=AsyncMock(return_value={"gpt-5.4"}),
        ),
    ):
        # Warm the probe cache exactly as the model picker does.
        access = await resolve_provider_model_access(tenant_id="tenant-a", model_ids=[_MODEL])
        assert access[_MODEL].accessible is False

        with pytest.raises(TenantModelPolicyError) as excinfo:
            await service._require_provider_model_entitlement("tenant-a", _MODEL)

    message = str(excinfo.value)
    assert "openai" in message
    assert "gpt-5.4-mini" in message
    classification = classify_agent_chat_error(
        error_type=type(excinfo.value).__name__,
        error_message=message,
        exc=excinfo.value,
        model=_MODEL,
    )
    assert classification["error_category"] == "model_policy"
    assert classification["error_source"] == _source_for_category("model_policy")


@pytest.mark.asyncio
async def test_exact_bedrock_profile_inventory_feeds_the_cache_only_dispatch_gate() -> None:
    service = TenantLLMService()
    remember_provider_model_access(
        tenant_id="tenant-a",
        provider="bedrock",
        credential_version_id="credential-v1",
        credential_mode="platform",
        model_ids={"bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"},
    )

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        pytest.raises(TenantModelPolicyError, match="claude-sonnet-4-6"),
    ):
        await service._require_provider_model_entitlement(
            "tenant-a",
            _BEDROCK_PROFILE,
            credential_mode="platform",
        )


@pytest.mark.asyncio
async def test_the_dispatch_gate_never_probes_a_provider_itself() -> None:
    """A cold cache must cost dispatch nothing -- no request, no refusal."""
    service = TenantLLMService()
    fetch = AsyncMock(return_value={"gpt-5.4"})
    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", fetch),
    ):
        await service._require_provider_model_entitlement("tenant-a", _MODEL)

    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_probe_never_reports_a_model_as_excluded() -> None:
    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch(
            "framework.llm.provider_model_access._fetch_provider_model_ids",
            new=AsyncMock(side_effect=OSError("provider unreachable")),
        ),
    ):
        access = await resolve_provider_model_access(tenant_id="tenant-a", model_ids=[_MODEL])

    assert access[_MODEL].accessible is None
    assert (
        resolve_model_dispatch_availability(
            _MODEL,
            pricing=_priceable(),
            credential_mode="byo",
            provider_access=access[_MODEL],
        ).available
        is True
    )


@pytest.mark.asyncio
async def test_a_slow_provider_probe_degrades_to_unknown_rather_than_delaying_the_picker() -> None:
    async def _never_answers(**_kwargs: object) -> set[str]:
        await asyncio.sleep(30)
        raise AssertionError("probe should have been abandoned")

    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch("framework.llm.provider_model_access._fetch_provider_model_ids", new=_never_answers),
    ):
        started = time.monotonic()
        access = await resolve_provider_model_access(
            tenant_id="tenant-a",
            model_ids=[_MODEL],
            deadline_s=0.05,
        )
        elapsed = time.monotonic() - started

    assert access[_MODEL].accessible is None
    assert elapsed < 1.0
    for task in list(_provider_model_access_inflight.values()):
        task.cancel()


@pytest.mark.asyncio
async def test_the_resolve_gate_itself_enforces_provider_entitlement() -> None:
    """The check must sit on `resolve_model`, not merely exist beside it."""
    service = TenantLLMService()
    resolved = ResolvedTenantModel(
        model=_MODEL,
        policy=TenantModelPolicy("platform", frozenset({_MODEL}), frozenset()),
    )
    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch(
            "framework.llm.provider_model_access._fetch_provider_model_ids",
            new=AsyncMock(return_value={"gpt-5.4"}),
        ),
        patch.object(TenantLLMService, "_resolve_policy_model", new=AsyncMock(return_value=resolved)),
    ):
        await resolve_provider_model_access(
            tenant_id="tenant-a",
            model_ids=[_MODEL],
            credential_mode="platform",
        )

        with pytest.raises(TenantModelPolicyError, match="do not include"):
            await service.resolve_model("tenant-a", _MODEL)


@pytest.mark.asyncio
async def test_a_cold_probe_cache_costs_the_dispatch_path_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building the cache key must not itself become a database read.

    The probe cache is keyed by credential version, so resolving credentials is
    what it takes to look one up -- and on a cold credential cache that is a
    database round trip, paid on the dispatch path for a lookup that is about
    to miss anyway. Nothing has been probed for this tenant and provider unless
    a key already exists, so that check comes first.
    """
    service = TenantLLMService()
    monkeypatch.setattr(
        get_model_catalog_service(),
        "_active",
        CatalogSnapshot(
            snapshot_id="catalog:inventory-unknown",
            fetched_at="2026-09-03T00:00:00+00:00",
            facts={},
            provenance={},
            source_versions={"openai_inventory": "unavailable"},
            available_model_ids=frozenset(),
        ),
    )
    resolve_credentials = AsyncMock(return_value=_credentials())
    with patch(
        "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
        new=resolve_credentials,
    ):
        await service._require_provider_model_entitlement(
            "tenant-never-probed",
            _MODEL,
            credential_mode="platform",
        )

    resolve_credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_cold_platform_dispatch_denies_model_omitted_by_authoritative_catalog_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cold direct request must not bypass an already-materialized platform inventory."""
    service = TenantLLMService()
    resolved = ResolvedTenantModel(
        model=_ANTHROPIC_MODEL,
        policy=TenantModelPolicy("platform", frozenset({_ANTHROPIC_MODEL}), frozenset()),
    )
    catalog_service = get_model_catalog_service()
    monkeypatch.setattr(
        catalog_service,
        "_active",
        CatalogSnapshot(
            snapshot_id="catalog:platform-inventory",
            fetched_at="2026-09-03T00:00:00+00:00",
            facts={},
            provenance={},
            source_versions={"anthropic_inventory": "inventory-v1"},
            available_model_ids=frozenset({_MODEL}),
        ),
    )
    resolve_credentials = AsyncMock(return_value=_credentials())
    with (
        patch(
            "framework.llm.provider_model_access.resolve_tenant_litellm_credentials",
            new=resolve_credentials,
        ),
        patch.object(TenantLLMService, "_resolve_policy_model", new=AsyncMock(return_value=resolved)),
        pytest.raises(TenantModelPolicyError, match="claude-sonnet-4-20250514"),
    ):
        await service.resolve_model("tenant-a", _ANTHROPIC_MODEL)

    resolve_credentials.assert_not_awaited()
