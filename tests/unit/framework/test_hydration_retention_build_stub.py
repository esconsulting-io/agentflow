"""Pure-function unit tests for ``framework.agents.hydration_retention``.

The integration tests in ``tests/integration/agents/test_hydration_retention.py``
exercise ``evict_stale_tool_results`` against a real conversation. This file
covers the small helper(s) whose behavior is decoupled from any framework
state.
"""

import json

import pytest

from framework.agents import hydration_retention
from framework.agents.hydration_retention import (
    EVICTION_SIZE_THRESHOLD,
    _build_stub,
    evict_stale_tool_results,
    is_active_eviction_stub,
)
from framework.models.enums import CACHED_TOOL_RESULT_KEY, MessageRole
from framework.registry import tool_registry
from framework.tools.result_serialization import ToolResultContractError

pytestmark = [pytest.mark.unit]


def _heavy_tool_is_evictable(tool_name: str, _tenant_id: str | None = None) -> bool:
    return tool_name == "heavy_tool"


@pytest.mark.parametrize(
    ("tool_name", "call_id"),
    [
        ("load_skill", "call_abc"),
        ("get_cached_result", "call_with-dashes"),
        ("retrieval", "call_with_underscores"),
    ],
)
def test_build_stub_format_with_valid_identifiers(tool_name: str, call_id: str) -> None:
    result = _build_stub(tool_name, call_id)
    assert result.startswith("[Evicted ")
    assert tool_name in result
    assert f"cache_id='{call_id}'" in result
    assert result.endswith(".]")


def test_evict_stale_tool_results_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    history = [
        {"role": MessageRole.USER, "content": "show me the rows"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "cache_123",
            "content": "x" * EVICTION_SIZE_THRESHOLD,
        },
        {"role": MessageRole.USER, "content": "second request"},
        {"role": MessageRole.USER, "content": "third request"},
        {"role": MessageRole.USER, "content": "now summarize them"},
    ]

    evict_stale_tool_results(history)
    after_first = [dict(message) for message in history]
    evict_stale_tool_results(history)

    assert history == after_first
    assert history[1]["content"] == (
        "[Evicted heavy_tool result. To re-fetch, call get_cached_result with cache_id='cache_123'.]"
    )


def test_cached_tool_result_summary_is_not_evicted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    summary = {"summary": "x" * EVICTION_SIZE_THRESHOLD, "cache_id": "cr_summary123"}
    content = json.dumps(summary)
    history = [
        {"role": MessageRole.USER, "content": "first request"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_summary",
            "content": content,
            CACHED_TOOL_RESULT_KEY: summary,
        },
        {"role": MessageRole.USER, "content": "next request"},
        {"role": MessageRole.USER, "content": "another request"},
        {"role": MessageRole.USER, "content": "third request"},
    ]

    evict_stale_tool_results(history)

    assert history[1]["content"] == content


def test_eviction_stub_preserves_canonical_artifact_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    history = [
        {"role": MessageRole.USER, "content": "first request"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_artifacts",
            "content": json.dumps({"artifact_ids": ["art_canvas_123"], "result": "x" * EVICTION_SIZE_THRESHOLD}),
        },
        {"role": MessageRole.USER, "content": "next request"},
        {"role": MessageRole.USER, "content": "another request"},
        {"role": MessageRole.USER, "content": "third request"},
    ]

    evict_stale_tool_results(history)

    assert 'artifact_ids=["art_canvas_123"]' in history[1]["content"]


def test_eviction_surfaces_malformed_persisted_artifact_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    history = [
        {"role": MessageRole.USER, "content": "first request"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_artifacts",
            "content": json.dumps({"artifact_ids": ["invalid"], "result": "x" * EVICTION_SIZE_THRESHOLD}),
        },
        {"role": MessageRole.USER, "content": "next request"},
        {"role": MessageRole.USER, "content": "another request"},
        {"role": MessageRole.USER, "content": "third request"},
    ]

    with pytest.raises(ToolResultContractError, match="canonical art_ IDs"):
        evict_stale_tool_results(history)


def test_eviction_uses_exact_size_and_real_turn_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)

    below_size = [
        {"role": MessageRole.USER, "content": "first"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_below_size",
            "content": "x" * (EVICTION_SIZE_THRESHOLD - 1),
        },
        {"role": MessageRole.USER, "content": "second"},
        {"role": MessageRole.USER, "content": "third"},
        {"role": MessageRole.USER, "content": "fourth"},
    ]
    evict_stale_tool_results(below_size)
    assert not below_size[1]["content"].startswith("[Evicted ")

    below_turns = [
        {"role": MessageRole.USER, "content": "first"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_below_turns",
            "content": "x" * EVICTION_SIZE_THRESHOLD,
        },
        {"role": MessageRole.USER, "content": "second"},
        {"role": MessageRole.USER, "content": "third"},
    ]
    evict_stale_tool_results(below_turns)
    assert not below_turns[1]["content"].startswith("[Evicted ")

    at_boundary = [
        {"role": MessageRole.USER, "content": "first"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_at_boundary",
            "content": "x" * EVICTION_SIZE_THRESHOLD,
        },
        {"role": MessageRole.USER, "content": "second"},
        {"role": MessageRole.USER, "content": "third"},
        {"role": MessageRole.USER, "content": "fourth"},
    ]
    evict_stale_tool_results(at_boundary)
    assert at_boundary[1]["content"].startswith("[Evicted ")


def test_active_eviction_stub_matches_only_current_tool_call() -> None:
    history = [
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_evicted",
            "content": _build_stub("heavy_tool", "call_evicted"),
        }
    ]

    assert is_active_eviction_stub(history, "call_evicted") is True
    assert is_active_eviction_stub(history, "call_other") is False
    assert (
        is_active_eviction_stub(
            [{"role": MessageRole.TOOL, "tool_call_id": "call_evicted", "content": "full result"}],
            "call_evicted",
        )
        is False
    )
    artifact_history = [
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_evicted",
            "content": _build_stub("heavy_tool", "call_evicted", artifact_ids=["art_canvas_123"]),
        }
    ]
    assert is_active_eviction_stub(artifact_history, "art_canvas_123") is True
    assert is_active_eviction_stub(artifact_history, "cr_123456abcdef") is False


def test_eviction_emits_governed_metrics_without_tenant_or_identifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    increments: list[tuple[str, list[str] | None, dict[str, object]]] = []
    histograms: list[tuple[str, float, list[str] | None, dict[str, object]]] = []
    monkeypatch.setattr(
        hydration_retention,
        "safe_increment",
        lambda metric, tags=None, **kwargs: increments.append((metric, tags, kwargs)),
        raising=False,
    )
    monkeypatch.setattr(
        hydration_retention,
        "safe_histogram",
        lambda metric, value, tags=None, **kwargs: histograms.append((metric, value, tags, kwargs)),
        raising=False,
    )

    history = [
        {"role": MessageRole.USER, "content": "first"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_private",
            "content": "x" * EVICTION_SIZE_THRESHOLD,
        },
        {"role": MessageRole.USER, "content": "second"},
        {"role": MessageRole.USER, "content": "third"},
        {"role": MessageRole.USER, "content": "fourth"},
    ]

    evict_stale_tool_results(history)

    assert increments == [
        (
            "context_ledger.events",
            ["decision:eviction", "outcome:applied"],
            {"include_tenant": False},
        )
    ]
    assert histograms == [
        (
            "context_ledger.evicted_payload_bytes",
            float(EVICTION_SIZE_THRESHOLD),
            ["decision:eviction", "outcome:applied"],
            {"include_tenant": False},
        )
    ]


def test_metrics_failure_never_changes_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)

    def _metrics_failure(*_args, **_kwargs):
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr("framework.observability.metrics.MetricsClient.get", _metrics_failure)
    history = [
        {"role": MessageRole.USER, "content": "first"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "call_metrics_down",
            "content": "x" * EVICTION_SIZE_THRESHOLD,
        },
        {"role": MessageRole.USER, "content": "second"},
        {"role": MessageRole.USER, "content": "third"},
        {"role": MessageRole.USER, "content": "fourth"},
    ]

    evict_stale_tool_results(history)

    assert history[1]["content"].startswith("[Evicted ")
