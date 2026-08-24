"""Unit tests for the process-wide resolved-LiteLLM-credential cache.

Credential resolution sits on the critical path before every model call and
costs two tenant-DB round trips. The cache that removes them is keyed by
``(tenant_id, model)``; a widened key would serve one tenant's decrypted API
key on another tenant's request, so the isolation tests here are the primary
guard and the latency win is secondary.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.llm import litellm_service
from framework.services import tenant_llm_service
from framework.services.tenant_llm_service import (
    _KEY_CACHE_MAX,
    _KEY_CACHE_TTL,
    ResolvedLiteLLMCredentials,
    TenantLLMService,
    _credential_cache,
    cached_tenant_litellm_credentials,
    invalidate_tenant_litellm_credentials,
    store_tenant_litellm_credentials,
)

pytestmark = pytest.mark.unit

_MODEL = "openai/gpt-5.4"
_OTHER_MODEL = "anthropic/claude-sonnet-4-5"


@pytest.fixture(autouse=True)
def _empty_credential_cache():
    _credential_cache.clear()
    yield
    _credential_cache.clear()


def _stub_resolver(monkeypatch, *, params_by_tenant: dict[str, dict[str, str]]) -> AsyncMock:
    """Patch the resolver so each tenant resolves to a distinguishable key."""

    async def resolve(tenant_id: str | None, _model: str) -> ResolvedLiteLLMCredentials:
        return ResolvedLiteLLMCredentials(dict(params_by_tenant[str(tenant_id)]))

    resolver = AsyncMock(side_effect=resolve)
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", resolver)
    return resolver


def _credential_span(response_metadata: dict) -> dict:
    spans = response_metadata["_trace_diagnostics"]["prepare_model_stream"]["spans"]
    credential_spans = [span for span in spans if span["name"] == "credential_lookup"]
    assert len(credential_spans) == 1, f"expected exactly one credential_lookup span, got {len(credential_spans)}"
    return credential_spans[0]


async def _cached_lookup(tenant_id: str | None, model: str, *, context: object) -> tuple[object, dict]:
    """Run one turn's credential lookup and return (credentials, its span)."""
    del context
    response_metadata: dict = {}
    credentials = await litellm_service._resolve_cached_litellm_credentials(
        tenant_id,
        target_model=model,
        response_metadata=response_metadata,
    )
    return credentials, _credential_span(response_metadata)


# ---------------------------------------------------------------------------
# Cache scope: survives the ExecutionContext that used to own it
# ---------------------------------------------------------------------------


async def test_second_turn_with_a_fresh_execution_context_hits_the_cache(monkeypatch):
    """The cache is process-wide, not per-execution.

    Each agent turn builds a new ExecutionContext. The old context-scoped cache
    was empty at the start of every one of them, so every turn re-resolved.
    """
    resolver = _stub_resolver(monkeypatch, params_by_tenant={"tenant-a": {"api_key": "sk-a"}})

    first_credentials, first_span = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())
    # A brand-new context object stands in for the next agent turn.
    second_credentials, second_span = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())

    assert resolver.await_count == 1
    assert first_span["result"]["cache_hit"] is False
    assert second_span["result"]["cache_hit"] is True
    assert first_credentials.params == {"api_key": "sk-a"}
    assert second_credentials.params == {"api_key": "sk-a"}


# ---------------------------------------------------------------------------
# Key isolation — a widened key is a cross-tenant credential leak
# ---------------------------------------------------------------------------


async def test_another_tenant_never_receives_a_cached_credential(monkeypatch):
    """Tenant B must never be handed tenant A's key."""
    resolver = _stub_resolver(
        monkeypatch,
        params_by_tenant={"tenant-a": {"api_key": "sk-tenant-a"}, "tenant-b": {"api_key": "sk-tenant-b"}},
    )

    a_credentials, _ = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())
    b_credentials, b_span = await _cached_lookup("tenant-b", _MODEL, context=SimpleNamespace())

    assert a_credentials.params == {"api_key": "sk-tenant-a"}
    assert b_credentials.params == {"api_key": "sk-tenant-b"}
    assert b_span["result"]["cache_hit"] is False
    assert resolver.await_count == 2


def test_cache_lookup_is_scoped_to_the_tenant_that_stored_it():
    store_tenant_litellm_credentials("tenant-a", _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk-tenant-a"}))

    assert cached_tenant_litellm_credentials("tenant-b", _MODEL) is None
    assert cached_tenant_litellm_credentials("tenant-a", _MODEL).params == {"api_key": "sk-tenant-a"}


def test_cache_preserves_billing_identity_with_the_credential_params():
    credentials = ResolvedLiteLLMCredentials(
        params={"api_key": "sk-tenant-a"},
        billing_scope_id="pbs_scope",
        credential_version_id="pcv_version",
        billing_scope_kind="byo",
    )

    store_tenant_litellm_credentials("tenant-a", _MODEL, credentials)

    cached = cached_tenant_litellm_credentials("tenant-a", _MODEL)
    assert cached == credentials


async def test_cache_hit_does_not_repeat_control_store_registration(monkeypatch):
    from config import settings as config_settings

    monkeypatch.setattr(
        config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(
        config_settings,
        "AGENTFLOW_INSTALLATION_ID",
        "a7c25862-630b-48d7-9af8-ed83afbcfb51",
    )
    service = TenantLLMService()
    service._tenant_uses_custom_keys = AsyncMock(return_value=False)
    service.secrets_manager.get_api_key = AsyncMock(return_value="sk-platform")
    register_scope = AsyncMock()
    register_version = AsyncMock()
    monkeypatch.setattr(tenant_llm_service, "register_provider_billing_scope", register_scope)
    monkeypatch.setattr(tenant_llm_service, "register_provider_credential_version", register_version)
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", service.resolve_litellm_credentials)

    first, first_span = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())
    second, second_span = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())

    assert first.billing_scope_kind == "platform"
    assert second == first
    assert first_span["result"]["cache_hit"] is False
    assert second_span["result"]["cache_hit"] is True
    assert register_scope.await_count == 1
    assert register_version.await_count == 1


async def test_a_different_model_does_not_reuse_the_cached_entry(monkeypatch):
    """Models can map to different providers, so a per-tenant-only key is wrong too."""
    resolver = _stub_resolver(monkeypatch, params_by_tenant={"tenant-a": {"api_key": "sk-a"}})

    _, first_span = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())
    _, second_span = await _cached_lookup("tenant-a", _OTHER_MODEL, context=SimpleNamespace())

    assert first_span["result"]["cache_hit"] is False
    assert second_span["result"]["cache_hit"] is False
    assert resolver.await_count == 2


def test_cache_lookup_is_scoped_to_the_model_that_stored_it():
    store_tenant_litellm_credentials("tenant-a", _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk-openai"}))

    assert cached_tenant_litellm_credentials("tenant-a", _OTHER_MODEL) is None


def test_a_tenantless_lookup_is_never_cached():
    """No tenant means no credentials to resolve and nothing safe to key on."""
    store_tenant_litellm_credentials(None, _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk-leaked"}))

    assert _credential_cache == {}
    assert cached_tenant_litellm_credentials(None, _MODEL) is None


# ---------------------------------------------------------------------------
# Expiry
# ---------------------------------------------------------------------------


class _FakeClock:
    """Drive only ``tenant_llm_service``'s clock.

    Patching ``time.monotonic`` globally would freeze the event loop's own
    scheduling, so the module attribute is replaced instead.
    """

    def __init__(self, monkeypatch) -> None:
        self.now = 1_000.0
        monkeypatch.setattr(tenant_llm_service, "time", SimpleNamespace(monotonic=lambda: self.now))

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_the_entry_expires_at_the_ttl(monkeypatch):
    clock = _FakeClock(monkeypatch)
    store_tenant_litellm_credentials("tenant-a", _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk-a"}))

    clock.advance(_KEY_CACHE_TTL - 0.001)
    assert cached_tenant_litellm_credentials("tenant-a", _MODEL) is not None

    clock.advance(0.001)
    assert cached_tenant_litellm_credentials("tenant-a", _MODEL) is None
    assert _credential_cache == {}


async def test_an_expired_entry_forces_a_fresh_resolution(monkeypatch):
    clock = _FakeClock(monkeypatch)
    resolver = _stub_resolver(monkeypatch, params_by_tenant={"tenant-a": {"api_key": "sk-a"}})

    await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())
    clock.advance(_KEY_CACHE_TTL + 1)
    _, span = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())

    assert span["result"]["cache_hit"] is False
    assert resolver.await_count == 2


# ---------------------------------------------------------------------------
# Invalidation on write
# ---------------------------------------------------------------------------


def test_a_tenant_write_path_busts_the_cached_credential():
    """Every credential-changing write funnels through ``_invalidate_tenant_caches``.

    A rotated key must not keep serving the old one until the TTL expires.
    """
    store_tenant_litellm_credentials("tenant-a", _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk-old"}))
    store_tenant_litellm_credentials("tenant-a", _OTHER_MODEL, ResolvedLiteLLMCredentials({"api_key": "sk-old"}))
    store_tenant_litellm_credentials("tenant-b", _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk-b"}))

    TenantLLMService()._invalidate_tenant_caches("tenant-a")

    assert cached_tenant_litellm_credentials("tenant-a", _MODEL) is None
    assert cached_tenant_litellm_credentials("tenant-a", _OTHER_MODEL) is None
    # An unrelated tenant keeps its entry.
    assert cached_tenant_litellm_credentials("tenant-b", _MODEL).params == {"api_key": "sk-b"}


async def test_a_rotated_key_is_served_immediately_after_invalidation(monkeypatch):
    keys = {"tenant-a": {"api_key": "sk-old"}}
    resolver = _stub_resolver(monkeypatch, params_by_tenant=keys)

    await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())
    keys["tenant-a"] = {"api_key": "sk-rotated"}
    invalidate_tenant_litellm_credentials("tenant-a")
    credentials, span = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())

    assert credentials.params == {"api_key": "sk-rotated"}
    assert span["result"]["cache_hit"] is False
    assert resolver.await_count == 2


# ---------------------------------------------------------------------------
# Negative results
# ---------------------------------------------------------------------------


async def test_a_failed_resolution_is_not_cached(monkeypatch):
    """A transient failure must not become a TTL-long outage for the tenant."""
    resolver = AsyncMock(side_effect=RuntimeError("tenant DB unavailable"))
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", resolver)

    with pytest.raises(RuntimeError, match="tenant DB unavailable"):
        await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())

    assert _credential_cache == {}

    resolver.side_effect = None
    resolver.return_value = ResolvedLiteLLMCredentials({"api_key": "sk-recovered"})
    credentials, _ = await _cached_lookup("tenant-a", _MODEL, context=SimpleNamespace())

    assert credentials.params == {"api_key": "sk-recovered"}


# ---------------------------------------------------------------------------
# Entry integrity
# ---------------------------------------------------------------------------


def test_mutating_returned_params_cannot_poison_the_shared_entry():
    """Consumers merge ``params`` into request kwargs; the entry is shared."""
    store_tenant_litellm_credentials("tenant-a", _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk-a"}))

    first = cached_tenant_litellm_credentials("tenant-a", _MODEL)
    first.params["api_key"] = "sk-attacker"
    first.params["aws_region_name"] = "elsewhere"

    assert cached_tenant_litellm_credentials("tenant-a", _MODEL).params == {"api_key": "sk-a"}


def test_mutating_the_stored_credentials_cannot_change_the_entry():
    credentials = ResolvedLiteLLMCredentials({"api_key": "sk-a"})
    store_tenant_litellm_credentials("tenant-a", _MODEL, credentials)
    credentials.params["api_key"] = "sk-mutated"

    assert cached_tenant_litellm_credentials("tenant-a", _MODEL).params == {"api_key": "sk-a"}


def test_the_cache_is_bounded_and_evicts_least_recently_used_entries():
    for index in range(_KEY_CACHE_MAX):
        store_tenant_litellm_credentials(f"tenant-{index}", _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk"}))
    # Touch the oldest entry so it is no longer the eviction candidate.
    assert cached_tenant_litellm_credentials("tenant-0", _MODEL) is not None
    store_tenant_litellm_credentials("tenant-overflow", _MODEL, ResolvedLiteLLMCredentials({"api_key": "sk"}))

    assert len(_credential_cache) == _KEY_CACHE_MAX
    assert cached_tenant_litellm_credentials("tenant-0", _MODEL) is not None
    assert cached_tenant_litellm_credentials("tenant-1", _MODEL) is None
