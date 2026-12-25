"""Pure-function unit tests for ``framework.agents.hydration_retention``.

The integration tests in ``tests/integration/agents/test_hydration_retention.py``
exercise batch eviction against a real conversation. This file covers the
stale-result predicate, watermark replay, and stub rendering, whose behavior is
decoupled from any framework state.
"""

import json

import pytest

from agentflow_core.agents import hydration_retention
from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.agents.hydration_retention import (
    EVICTION_SIZE_THRESHOLD,
    evict_tool_results_for_compaction,
    replay_tool_result_evictions,
    stale_tool_results,
)
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.eviction_stubs import _build_stub, is_active_eviction_stub
from agentflow_core.domain_errors import ToolResultContractError
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.tools.registry import tool_registry

_RESULT_SEQ = 2


def _heavy_tool_is_evictable(tool_name: str, _tenant_id: str | None = None) -> bool:
    return tool_name == "heavy_tool"


def _heavy_result(call_id: str, content: str, *, seq: int = _RESULT_SEQ, **extra: object) -> dict:
    return {
        "role": MessageRole.TOOL,
        "name": "heavy_tool",
        "tool_call_id": call_id,
        "content": content,
        SEQ_KEY: seq,
        **extra,
    }


def _users(*texts: str) -> list[dict]:
    return [{"role": MessageRole.USER, "content": text} for text in texts]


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


def test_replay_stubs_only_stale_results_at_or_below_the_watermark(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    payload = "x" * EVICTION_SIZE_THRESHOLD

    def history() -> list[dict]:
        return [*_users("show me the rows"), _heavy_result("cache_123", payload), *_users("second", "third", "fourth")]

    below = history()
    replay_tool_result_evictions(below, _RESULT_SEQ - 1)
    assert below[1]["content"] == payload

    unset = history()
    replay_tool_result_evictions(unset, None)
    assert unset[1]["content"] == payload

    covered = history()
    replay_tool_result_evictions(covered, _RESULT_SEQ)
    after_first = [dict(message) for message in covered]
    replay_tool_result_evictions(covered, _RESULT_SEQ)
    assert covered == after_first
    assert covered[1]["content"] == (
        "[Evicted heavy_tool result. To re-fetch, call get_cached_result with cache_id='cache_123'.]"
    )


def test_cached_tool_result_summary_is_never_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    summary = {"summary": "x" * EVICTION_SIZE_THRESHOLD, "cache_id": "cr_summary123"}
    content = json.dumps(summary)
    history = [
        *_users("first request"),
        _heavy_result("call_summary", content, **{CACHED_TOOL_RESULT_KEY: summary}),
        *_users("next request", "another request", "third request"),
    ]

    replay_tool_result_evictions(history, _RESULT_SEQ)

    assert history[1]["content"] == content


def test_eviction_stub_preserves_canonical_artifact_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    content = json.dumps({"artifact_ids": ["art_canvas_123"], "result": "x" * EVICTION_SIZE_THRESHOLD})
    history = [*_users("first request"), _heavy_result("call_artifacts", content), *_users("next", "another", "third")]

    replay_tool_result_evictions(history, _RESULT_SEQ)

    assert 'artifact_ids=["art_canvas_123"]' in history[1]["content"]


def test_eviction_surfaces_malformed_persisted_artifact_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    content = json.dumps({"artifact_ids": ["invalid"], "result": "x" * EVICTION_SIZE_THRESHOLD})
    history = [*_users("first request"), _heavy_result("call_artifacts", content), *_users("next", "another", "third")]

    with pytest.raises(ToolResultContractError, match="canonical art_ IDs"):
        replay_tool_result_evictions(history, _RESULT_SEQ)


def test_stale_results_use_exact_size_real_turn_boundaries_and_a_durable_seq(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    full = "x" * EVICTION_SIZE_THRESHOLD

    assert stale_tool_results([*_users("first"), _heavy_result("c", full[:-1]), *_users("a", "b", "c")]) == []
    assert stale_tool_results([*_users("first"), _heavy_result("c", full), *_users("a", "b")]) == []
    assert stale_tool_results([*_users("first"), _heavy_result("c", full), *_users("a", "b", "c")]) == [1]

    unsequenced = _heavy_result("c", full)
    del unsequenced[SEQ_KEY]
    assert stale_tool_results([*_users("first"), unsequenced, *_users("a", "b", "c")]) == []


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


def test_replay_keeps_a_covered_result_stubbed_when_it_is_no_longer_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a regenerate that removes later turns makes a covered result replay in full."""
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    history = [*_users("first"), _heavy_result("call_young", "x" * EVICTION_SIZE_THRESHOLD), *_users("regenerated")]
    assert stale_tool_results(history) == []

    replay_tool_result_evictions(history, _RESULT_SEQ)

    assert history[1]["content"].startswith("[Evicted heavy_tool result.")


class _RecordingWatermark:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, int]] = []

    async def __call__(self, conversation_id: str, scope_key: str | None, through_seq: int) -> None:
        self.calls.append((conversation_id, scope_key, through_seq))


async def _compaction_batch(history: list[dict], monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None, int]]:
    watermark = _RecordingWatermark()
    monkeypatch.setattr(ConversationService, "advance_tool_result_eviction_watermark", watermark)
    await evict_tool_results_for_compaction(
        history,
        conversation_id="conv_batch",
        scope_key=None,
        model="openai/gpt-5.4",
        memory_manager=ConversationMemoryManager(),
        compaction_forced=True,
    )
    return watermark.calls


async def test_batch_watermark_stops_below_a_younger_result_with_a_lower_seq(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a batch's watermark covers a result that is not stale yet, which would later stub it
    without a batch decision."""
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    payload = "x" * EVICTION_SIZE_THRESHOLD
    history = [
        *_users("first"),
        _heavy_result("call_old", payload, seq=2),
        _heavy_result("call_late", payload, seq=9),
        *_users("second", "third"),
        _heavy_result("call_young", payload, seq=5),
        *_users("fourth"),
    ]

    assert await _compaction_batch(history, monkeypatch) == [("conv_batch", None, 2)]
    assert history[1]["content"].startswith("[Evicted ")
    assert history[2]["content"] == payload
    assert history[5]["content"] == payload


async def test_batch_emits_governed_metrics_without_tenant_or_identifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)
    increments: list[tuple[str, list[str] | None, dict[str, object]]] = []
    histograms: list[tuple[str, float, list[str] | None, dict[str, object]]] = []
    monkeypatch.setattr(
        hydration_retention,
        "safe_increment",
        lambda metric, tags=None, **kwargs: increments.append((metric, tags, kwargs)),
    )
    monkeypatch.setattr(
        hydration_retention,
        "safe_histogram",
        lambda metric, value, tags=None, **kwargs: histograms.append((metric, value, tags, kwargs)),
    )
    history = [*_users("first"), _heavy_result("call_private", "x" * EVICTION_SIZE_THRESHOLD), *_users("a", "b", "c")]

    await _compaction_batch(history, monkeypatch)

    assert increments == [
        ("context_ledger.events", ["decision:eviction", "outcome:applied"], {"include_tenant": False})
    ]
    assert histograms == [
        (
            "context_ledger.evicted_payload_bytes",
            float(EVICTION_SIZE_THRESHOLD),
            ["decision:eviction", "outcome:applied"],
            {"include_tenant": False},
        )
    ]


async def test_metrics_failure_never_changes_a_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_registry, "is_evictable", _heavy_tool_is_evictable)

    def _metrics_failure(*_args, **_kwargs):
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr("agentflow_core.observability.metrics.MetricsClient.get", _metrics_failure)
    history = [*_users("first"), _heavy_result("call_down", "x" * EVICTION_SIZE_THRESHOLD), *_users("a", "b", "c")]

    assert await _compaction_batch(history, monkeypatch) == [("conv_batch", None, _RESULT_SEQ)]
    assert history[1]["content"].startswith("[Evicted ")
