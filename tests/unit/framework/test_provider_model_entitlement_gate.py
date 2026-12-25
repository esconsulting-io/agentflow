"""Provider entitlement gates selection independently of billing readiness.

The provider already knows which models a credential can reach, and it used to
answer that question on every ``/models`` listing -- so a model the
provider excludes stayed in the picker and failed as a raw 404 after dispatch.
Folding the probe into `resolve_model_access_availability` and the resolve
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

from agentflow_core.agent_chat_error_classifier import _source_for_category, classify_agent_chat_error
from agentflow_core.llm.provider_model_access import ProviderModelAccess, _access_caches, remember_target_model_access
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy, TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import resolve_provider_model_access
from agentflow_core.tenant_models.model_settings import resolve_model_access_availability
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from tests.fixtures.provider_model_listing import ProviderModelListing

_MODEL = "openai/gpt-5.4-mini"
_PROVIDER_LISTING = "agentflow_core.llm.provider_model_access.get_provider_metadata_client"
_ANTHROPIC_MODEL = "anthropic/claude-sonnet-4-6"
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
    _access_caches.probes.clear()
    _access_caches.targets.clear()
    _access_caches.inflight.clear()
    yield
    _access_caches.probes.clear()
    _access_caches.targets.clear()
    _access_caches.inflight.clear()


def test_definitive_provider_exclusion_hides_a_priceable_model() -> None:
    availability = resolve_model_access_availability(
        _MODEL,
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
    baseline = resolve_model_access_availability(
        _MODEL,
    )
    with_probe = resolve_model_access_availability(
        _MODEL,
        provider_access=provider_access,
    )

    assert with_probe == baseline
    assert with_probe.available is True


def test_execution_catalog_fails_closed_when_supported_provider_access_is_unknown() -> None:
    availability = resolve_model_access_availability(
        _MODEL,
        provider_access=ProviderModelAccess(accessible=None, reason="probe timed out"),
        require_provider_access=True,
    )

    assert availability.available is False
    assert availability.pricing_mode == "unavailable"
    assert availability.reason == "probe timed out"


async def test_dispatch_is_refused_before_the_provider_call_when_the_probe_excludes_the_model() -> None:
    service = TenantLLMService()
    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch(
            "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
            ProviderModelListing({"openai": {"gpt-5.4"}}).client_for,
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


async def test_exact_bedrock_profile_inventory_feeds_the_cache_only_dispatch_gate() -> None:
    service = TenantLLMService()
    remember_target_model_access(
        tenant_id="tenant-a",
        provider="bedrock",
        credential_version_id="credential-v1",
        credential_mode="platform",
        checked_model_ids={_BEDROCK_PROFILE},
        available_model_ids=set(),
        observed_at=time.monotonic(),
        expires_at=time.monotonic() + 30,
    )

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        pytest.raises(TenantModelPolicyError, match="claude-sonnet-4-6"),
    ):
        await service._require_provider_model_entitlement(
            "tenant-a",
            _BEDROCK_PROFILE,
            credential_mode="platform",
        )


async def test_the_dispatch_gate_never_probes_a_provider_itself() -> None:
    """A cold cache must cost dispatch nothing -- no request, no refusal."""
    service = TenantLLMService()
    listing = ProviderModelListing({"openai": {"gpt-5.4"}})
    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch(_PROVIDER_LISTING, listing.client_for),
    ):
        await service._require_provider_model_entitlement("tenant-a", _MODEL)

    assert listing.total_calls == 0


async def test_a_failed_probe_never_reports_a_model_as_excluded() -> None:
    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch(
            "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
            ProviderModelListing({"openai": OSError("provider unreachable")}).client_for,
        ),
    ):
        access = await resolve_provider_model_access(tenant_id="tenant-a", model_ids=[_MODEL])

    assert access[_MODEL].accessible is None
    assert (
        resolve_model_access_availability(
            _MODEL,
            provider_access=access[_MODEL],
        ).available
        is True
    )


async def test_a_slow_provider_probe_degrades_to_unknown_rather_than_delaying_the_picker() -> None:
    async def _never_answers() -> set[str]:
        await asyncio.Event().wait()
        raise AssertionError("probe should have been abandoned")

    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch(
            "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
            ProviderModelListing({"openai": _never_answers}).client_for,
        ),
    ):
        # The probe never answers, so any result at all proves the deadline abandoned it.
        access = await resolve_provider_model_access(
            tenant_id="tenant-a",
            model_ids=[_MODEL],
            deadline_s=0.05,
        )

    assert access[_MODEL].accessible is None
    for task in list(_access_caches.inflight.values()):
        task.cancel()


async def test_the_resolve_gate_itself_enforces_provider_entitlement() -> None:
    """The check must sit on `resolve_model`, not merely exist beside it."""
    service = TenantLLMService()
    policy = TenantModelPolicy("platform", frozenset({"openai"}), frozenset(), enabled_models=frozenset({_MODEL}))
    with (
        patch(
            "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_credentials()),
        ),
        patch(
            "agentflow_core.llm.provider_model_access.get_provider_metadata_client",
            ProviderModelListing({"openai": {"gpt-5.4"}}).client_for,
        ),
        # The tenant policy allows the model, so only provider entitlement can refuse it.
        patch.object(TenantLLMService, "get_model_policy", new=AsyncMock(return_value=policy)),
    ):
        await resolve_provider_model_access(
            tenant_id="tenant-a",
            model_ids=[_MODEL],
            credential_mode="platform",
        )

        with pytest.raises(TenantModelPolicyError, match="do not include"):
            await service.resolve_model("tenant-a", _MODEL, allow_fallback=False)


async def test_a_cold_probe_cache_costs_the_dispatch_path_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building the cache key must not itself become a database read.

    The probe cache is keyed by credential version, so resolving credentials is
    what it takes to look one up -- and on a cold credential cache that is a
    database round trip, paid on the dispatch path for a lookup that is about
    to miss anyway. Nothing has been probed for this tenant and provider unless
    a key already exists, so that check comes first.
    """
    service = TenantLLMService()
    resolve_credentials = AsyncMock(return_value=_credentials())
    with patch(
        "agentflow_core.llm.tenant_resolution.resolve_tenant_litellm_credentials",
        new=resolve_credentials,
    ):
        await service._require_provider_model_entitlement(
            "tenant-never-probed",
            _MODEL,
            credential_mode="platform",
        )

    resolve_credentials.assert_not_awaited()
