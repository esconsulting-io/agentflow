"""Unit tests for KB registry hit/miss cache metrics.

Mirrors the prompt-block registry metric shape: every lookup through
``kb_registry.get_by_id`` / ``get_by_name`` emits a ``kb_registry_cache``
counter tagged with ``event:hit|miss`` and ``lookup:id|name`` so we can
graph hit-rate in DataDog and catch regressions before they hit users.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.knowledge import kb_registry

pytestmark = pytest.mark.unit


@pytest.fixture()
def _mock_metrics_client():
    """Patch MetricsClient.get() so we can inspect increment calls."""
    client = MagicMock()
    with patch("framework.observability.metrics.MetricsClient.get", return_value=client):
        yield client


@pytest.fixture(autouse=True)
def _clean_registry():
    """Reset the module-level KB registry before and after each test."""
    kb_registry._knowledge_bases.clear()
    kb_registry._name_to_id.clear()
    yield
    kb_registry._knowledge_bases.clear()
    kb_registry._name_to_id.clear()


def _make_mock_kb(name: str, kb_id: str) -> MagicMock:
    kb = MagicMock()
    kb.id = kb_id
    kb.name = name
    kb.initialize = AsyncMock()
    return kb


def _kb_registry_calls(client: MagicMock) -> list:
    return [c for c in client.increment.call_args_list if c.args and c.args[0] == "kb_registry_cache"]


def test_get_by_id_miss_emits_miss_metric(_mock_metrics_client):
    with patch("framework.knowledge.kb_registry._tenant_key", return_value="tenant_a"):
        result = kb_registry.get_by_id("nonexistent")

    assert result is None
    calls = _kb_registry_calls(_mock_metrics_client)
    assert len(calls) == 1
    tags = calls[0].kwargs.get("tags", [])
    assert "event:miss" in tags
    assert "lookup:id" in tags


@pytest.mark.asyncio
async def test_get_by_id_hit_emits_hit_metric(_mock_metrics_client):
    kb = _make_mock_kb("docs", "kb-1")
    with patch("framework.knowledge.kb_registry._tenant_key", return_value="tenant_a"):
        await kb_registry.register(kb, auto_initialize=False)
        _mock_metrics_client.reset_mock()

        result = kb_registry.get_by_id("kb-1")

    assert result is kb
    calls = _kb_registry_calls(_mock_metrics_client)
    assert len(calls) == 1
    tags = calls[0].kwargs.get("tags", [])
    assert "event:hit" in tags
    assert "lookup:id" in tags


def test_get_by_name_miss_emits_miss_metric(_mock_metrics_client):
    with patch("framework.knowledge.kb_registry._tenant_key", return_value="tenant_a"):
        result = kb_registry.get_by_name("missing")

    assert result is None
    calls = _kb_registry_calls(_mock_metrics_client)
    assert len(calls) == 1
    tags = calls[0].kwargs.get("tags", [])
    assert "event:miss" in tags
    assert "lookup:name" in tags


@pytest.mark.asyncio
async def test_get_by_name_hit_emits_hit_metric(_mock_metrics_client):
    kb = _make_mock_kb("docs", "kb-1")
    with patch("framework.knowledge.kb_registry._tenant_key", return_value="tenant_a"):
        await kb_registry.register(kb, auto_initialize=False)
        _mock_metrics_client.reset_mock()

        result = kb_registry.get_by_name("docs")

    assert result is kb
    calls = _kb_registry_calls(_mock_metrics_client)
    assert len(calls) == 1
    tags = calls[0].kwargs.get("tags", [])
    assert "event:hit" in tags
    assert "lookup:name" in tags


@pytest.mark.asyncio
async def test_miss_then_hit_sequence_emits_both_events(_mock_metrics_client):
    """A cold lookup followed by a warm one should emit miss then hit —
    this is the core regression signal the dashboard will watch."""
    kb = _make_mock_kb("docs", "kb-1")

    with patch("framework.knowledge.kb_registry._tenant_key", return_value="tenant_a"):
        # Cold miss before register.
        assert kb_registry.get_by_id("kb-1") is None
        await kb_registry.register(kb, auto_initialize=False)
        # Warm hit after register.
        assert kb_registry.get_by_id("kb-1") is kb

    calls = _kb_registry_calls(_mock_metrics_client)
    assert len(calls) == 2
    miss_tags = calls[0].kwargs.get("tags", [])
    hit_tags = calls[1].kwargs.get("tags", [])
    assert "event:miss" in miss_tags and "lookup:id" in miss_tags
    assert "event:hit" in hit_tags and "lookup:id" in hit_tags


@pytest.mark.asyncio
async def test_get_composite_emits_single_metric_with_composite_tag(_mock_metrics_client):
    """``get()`` is a composite helper that tries id then name. Emitting from
    both underlying lookups would double-count every name-lookup call and
    inflate the miss rate on the dashboard. Pin the single-emit contract."""
    kb = _make_mock_kb("docs", "kb-1")
    with patch("framework.knowledge.kb_registry._tenant_key", return_value="tenant_a"):
        await kb_registry.register(kb, auto_initialize=False)
        # Name lookup via the composite helper — id path misses, name path hits.
        result = kb_registry.get("docs")

    assert result is kb
    calls = _kb_registry_calls(_mock_metrics_client)
    # Exactly one metric, not two (pre-fix this would have been
    # ``miss:id`` + ``hit:name``).
    assert len(calls) == 1
    tags = calls[0].kwargs.get("tags", [])
    assert "event:hit" in tags
    assert "lookup:composite" in tags
    assert "lookup:id" not in tags
    assert "lookup:name" not in tags


@pytest.mark.asyncio
async def test_get_composite_miss_emits_composite_miss(_mock_metrics_client):
    with patch("framework.knowledge.kb_registry._tenant_key", return_value="tenant_a"):
        result = kb_registry.get("never-registered")

    assert result is None
    calls = _kb_registry_calls(_mock_metrics_client)
    assert len(calls) == 1
    tags = calls[0].kwargs.get("tags", [])
    assert "event:miss" in tags
    assert "lookup:composite" in tags


def test_emit_cache_metric_swallows_metrics_client_errors():
    """A broken MetricsClient must not break KB lookups — the safe_increment
    helper the emitter routes through swallows every exception."""
    with patch(
        "framework.observability.metrics.MetricsClient.get",
        side_effect=RuntimeError("datadog down"),
    ):
        # Direct calls on both event types; neither may raise.
        kb_registry._emit_cache_metric("hit", "id")
        kb_registry._emit_cache_metric("miss", "name")
