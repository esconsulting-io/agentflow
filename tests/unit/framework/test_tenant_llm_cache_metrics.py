"""Unit tests for the TenantLLMService cache-hit observability.

This PR confirmed that tenant API key resolution is already cached across
every layer (``_custom_keys_cache`` 60s, ``_key_cache`` 30s,
``SecretsManagerService`` process-permanent). These tests guard the new
per-cache hit/miss counters so we can verify the caches are still earning
their TTLs in production and pin down the current behavior in unit tests
so future refactors don't silently regress it.
"""

from __future__ import annotations

import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.services.tenant_llm_service import TenantLLMService, _emit_cache_metric

pytestmark = pytest.mark.unit


@pytest.fixture()
def _mock_metrics_client():
    client = MagicMock()
    with patch("framework.observability.metrics.MetricsClient.get", return_value=client):
        yield client


# ---------------------------------------------------------------------------
# _emit_cache_metric
# ---------------------------------------------------------------------------


def test_emit_cache_metric_hit(_mock_metrics_client):
    _emit_cache_metric("custom_keys", hit=True)
    _mock_metrics_client.increment.assert_called_once_with(
        "tenant_llm.cache",
        tags=["cache:custom_keys", "outcome:hit"],
    )


def test_emit_cache_metric_miss(_mock_metrics_client):
    _emit_cache_metric("tenant_key", hit=False)
    _mock_metrics_client.increment.assert_called_once_with(
        "tenant_llm.cache",
        tags=["cache:tenant_key", "outcome:miss"],
    )


def test_emit_cache_metric_swallows_metrics_client_errors():
    """Broken DataDog client must not break tenant key resolution."""
    with patch(
        "framework.observability.metrics.MetricsClient.get",
        side_effect=RuntimeError("datadog down"),
    ):
        _emit_cache_metric("custom_keys", hit=True)
        _emit_cache_metric("tenant_key", hit=False)


# ---------------------------------------------------------------------------
# _custom_keys_cache hit/miss path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_keys_cache_hit_emits_hit_metric(_mock_metrics_client):
    svc = TenantLLMService()
    # Seed the cache with a fresh entry so the next read is a hit.
    svc._custom_keys_cache["tenant-a"] = (True, time.monotonic() + 30)

    result = await svc._tenant_uses_custom_keys("tenant-a")
    assert result is True

    # Exactly one cache hit counter.
    hit_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args[0] == "tenant_llm.cache"
        and "cache:custom_keys" in call.kwargs["tags"]
        and "outcome:hit" in call.kwargs["tags"]
    ]
    assert len(hit_calls) == 1


@pytest.mark.asyncio
async def test_custom_keys_cache_expired_entry_counts_as_miss(_mock_metrics_client):
    """An expired cache entry must trigger the miss path (and its metric)
    even though the dict has a key. DB errors propagate to the caller —
    a transient DB hiccup must NOT silently downgrade a BYO tenant to
    platform keys.
    """
    svc = TenantLLMService()
    svc._custom_keys_cache["tenant-a"] = (True, time.monotonic() - 1)  # already expired

    with patch("framework.services.tenant_llm_service.get_database") as mock_db:
        mock_db.side_effect = RuntimeError("stop here")
        with pytest.raises(RuntimeError, match="stop here"):
            await svc._tenant_uses_custom_keys("tenant-a")

    # A miss was recorded for the expired entry.
    miss_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args[0] == "tenant_llm.cache"
        and "cache:custom_keys" in call.kwargs["tags"]
        and "outcome:miss" in call.kwargs["tags"]
    ]
    assert len(miss_calls) == 1


# ---------------------------------------------------------------------------
# _key_cache hit/miss path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tenant_key_cache_hit_emits_hit_metric(_mock_metrics_client):
    svc = TenantLLMService()
    svc._key_cache[("tenant-a", "openai")] = ("sk-cached", time.monotonic() + 10)

    result = await svc._get_tenant_key("tenant-a", "openai")
    assert result == "sk-cached"

    hit_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args[0] == "tenant_llm.cache"
        and "cache:tenant_key" in call.kwargs["tags"]
        and "outcome:hit" in call.kwargs["tags"]
    ]
    assert len(hit_calls) == 1


@pytest.mark.asyncio
async def test_tenant_key_cache_miss_emits_miss_metric(_mock_metrics_client):
    svc = TenantLLMService()

    async def _fake_fetch(tenant_id, provider):
        return "sk-fresh"

    with patch.object(svc, "_fetch_and_decrypt_tenant_key", side_effect=_fake_fetch):
        result = await svc._get_tenant_key("tenant-a", "openai")

    assert result == "sk-fresh"
    # Cache now populated.
    assert svc._key_cache[("tenant-a", "openai")][0] == "sk-fresh"

    miss_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args[0] == "tenant_llm.cache"
        and "cache:tenant_key" in call.kwargs["tags"]
        and "outcome:miss" in call.kwargs["tags"]
    ]
    assert len(miss_calls) == 1


@pytest.mark.asyncio
async def test_tenant_key_cache_expired_entry_counts_as_miss(_mock_metrics_client):
    svc = TenantLLMService()
    svc._key_cache[("tenant-a", "openai")] = ("sk-stale", time.monotonic() - 1)

    async def _fake_fetch(tenant_id, provider):
        return "sk-fresh"

    with patch.object(svc, "_fetch_and_decrypt_tenant_key", side_effect=_fake_fetch):
        result = await svc._get_tenant_key("tenant-a", "openai")

    # Fresh value returned, not the stale one.
    assert result == "sk-fresh"

    miss_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args[0] == "tenant_llm.cache"
        and "cache:tenant_key" in call.kwargs["tags"]
        and "outcome:miss" in call.kwargs["tags"]
    ]
    assert len(miss_calls) == 1


# ---------------------------------------------------------------------------
# Multi-call cache reuse (the actual "is this cached?" audit assertion)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repeated_tenant_key_reads_hit_cache_after_first(_mock_metrics_client):
    """Audit assertion: after the first call, repeated reads of the same
    (tenant, provider) skip the expensive fetch path. The metrics should
    show exactly one miss followed by N hits.
    """
    svc = TenantLLMService()

    fetch_calls = 0

    async def _fake_fetch(tenant_id, provider):
        nonlocal fetch_calls
        fetch_calls += 1
        return "sk-cached-value"

    with patch.object(svc, "_fetch_and_decrypt_tenant_key", side_effect=_fake_fetch):
        # First call: miss → DB fetch.
        result_1 = await svc._get_tenant_key("tenant-a", "openai")
        # Next 4 calls: all hits.
        for _ in range(4):
            await svc._get_tenant_key("tenant-a", "openai")

    assert result_1 == "sk-cached-value"
    assert fetch_calls == 1, "Expected exactly one DB fetch across 5 calls"

    tenant_key_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args[0] == "tenant_llm.cache" and "cache:tenant_key" in call.kwargs["tags"]
    ]
    assert len(tenant_key_calls) == 5  # one per call
    miss_count = sum(1 for c in tenant_key_calls if "outcome:miss" in c.kwargs["tags"])
    hit_count = sum(1 for c in tenant_key_calls if "outcome:hit" in c.kwargs["tags"])
    assert miss_count == 1
    assert hit_count == 4


@pytest.mark.asyncio
async def test_update_model_preferences_filters_to_active_configuration():
    svc = TenantLLMService()
    config = SimpleNamespace(
        provider="OPENAI",
        model_preferences={"chat": "old"},
        updated_by_user_id=None,
    )

    class _FakeResult:
        def scalar_one_or_none(self):
            return config

        def first(self):
            return ([], [])

        def scalars(self):
            return self

        def all(self):
            return [config]

    class _FakeSession:
        def __init__(self):
            self.statement = None
            self.committed = False
            self.refreshed = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def execute(self, statement, *_args, **_kwargs):
            if self.statement is None and "llm_configurations" in str(statement):
                self.statement = statement
            return _FakeResult()

        async def commit(self):
            self.committed = True

        async def flush(self):
            return None

        async def refresh(self, refreshed_config):
            self.refreshed = refreshed_config

    session = _FakeSession()

    class _FakeDB:
        def async_session_factory(self):
            return session

    @contextlib.asynccontextmanager
    async def _fake_database_for_tenant(_tenant_id):
        yield _FakeDB()

    svc._database_for_tenant = _fake_database_for_tenant  # type: ignore[method-assign]
    svc._lock_model_policy_state_in_session = AsyncMock(
        return_value=SimpleNamespace(
            mode="platform",
            disabled_providers=frozenset(),
            enabled_models=frozenset(),
            disabled_models=frozenset(),
        )
    )
    svc._key_cache[("tenant-a", "OPENAI")] = ("sk-old", time.monotonic() + 30)

    updated = await svc.update_model_preferences(
        tenant_id="tenant-a",
        provider="openai",
        model_preferences={"chat": "new"},
        user_id="auth0|user",
    )

    compiled = str(session.statement.compile(compile_kwargs={"literal_binds": True}))
    assert "llm_configurations.is_active" in compiled
    assert updated.model_preferences == {"chat": "new"}
    assert updated.updated_by_user_id == "auth0|user"
    assert session.committed is True
    assert session.refreshed is config
    assert ("tenant-a", "OPENAI") not in svc._key_cache
