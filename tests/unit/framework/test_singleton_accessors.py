"""Pin the singleton contract for ``functools.cache``-backed accessors.

Several module-level "get the shared instance" helpers in framework/ used
to be the manual ``_instance = None; if _instance is None: _instance = ...``
pattern; they are now ``@functools.cache``-decorated factory functions.

The contract callers rely on:
* repeated calls return the same object so per-instance state (response
  futures, decrypted-key caches, statsd handles) is actually shared;
* tests can fully reset the singleton by calling ``cache_clear()``.
"""

from __future__ import annotations

import pytest


def test_metrics_client_get_returns_singleton():
    from agentflow_core.observability.metrics import MetricsClient, _cached_metrics_client

    _cached_metrics_client.cache_clear()
    try:
        first = MetricsClient.get()
        second = MetricsClient.get()
        assert first is second
    finally:
        _cached_metrics_client.cache_clear()


def test_metrics_client_get_cache_clear_creates_fresh_instance():
    from agentflow_core.observability.metrics import MetricsClient, _cached_metrics_client

    _cached_metrics_client.cache_clear()
    try:
        original = MetricsClient.get()
        _cached_metrics_client.cache_clear()
        replacement = MetricsClient.get()
        assert original is not replacement
    finally:
        _cached_metrics_client.cache_clear()


def test_get_approval_manager_returns_singleton():
    from agentflow_core.tools.approval_manager import get_approval_manager

    get_approval_manager.cache_clear()
    try:
        first = get_approval_manager()
        second = get_approval_manager()
        assert first is second
    finally:
        get_approval_manager.cache_clear()


def test_get_approval_manager_cache_clear_creates_fresh_instance():
    from agentflow_core.tools.approval_manager import get_approval_manager

    get_approval_manager.cache_clear()
    try:
        original = get_approval_manager()
        get_approval_manager.cache_clear()
        replacement = get_approval_manager()
        assert original is not replacement
    finally:
        get_approval_manager.cache_clear()


def test_get_encryption_service_returns_singleton(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    from agentflow_core.utils.encryption import get_encryption_service

    get_encryption_service.cache_clear()
    try:
        first = get_encryption_service()
        second = get_encryption_service()
        assert first is second
    finally:
        get_encryption_service.cache_clear()


def test_get_encryption_service_cache_clear_creates_fresh_instance(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    from agentflow_core.utils.encryption import get_encryption_service

    get_encryption_service.cache_clear()
    try:
        original = get_encryption_service()
        get_encryption_service.cache_clear()
        replacement = get_encryption_service()
        assert original is not replacement
    finally:
        get_encryption_service.cache_clear()


def test_get_encryption_service_propagates_missing_key_each_call(monkeypatch):
    """A missing ``ENCRYPTION_KEY`` must keep raising — cache must not memo
    a half-built singleton, or callers would see a failed first attempt
    swallow into a silent ``None`` on every subsequent call.
    """
    monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
    from agentflow_core.utils.encryption import get_encryption_service

    get_encryption_service.cache_clear()
    try:
        with pytest.raises(ValueError, match="ENCRYPTION_KEY"):
            get_encryption_service()
        # Still raises on a second call — failed construction must not be cached.
        with pytest.raises(ValueError, match="ENCRYPTION_KEY"):
            get_encryption_service()
    finally:
        get_encryption_service.cache_clear()


def test_get_tenant_llm_service_returns_singleton():
    from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service

    get_tenant_llm_service.cache_clear()
    try:
        first = get_tenant_llm_service()
        second = get_tenant_llm_service()
        assert first is second
    finally:
        get_tenant_llm_service.cache_clear()
