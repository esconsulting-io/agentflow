"""Pure-function unit tests for ``framework.agents.hydration_retention``.

The integration tests in ``tests/integration/agents/test_hydration_retention.py``
exercise ``evict_stale_tool_results`` against a real conversation. This file
covers the small helper(s) whose behavior is decoupled from any framework
state.
"""

import pytest

from framework.agents.hydration_retention import _build_stub, evict_stale_tool_results
from framework.models.enums import MessageRole
from framework.registry import tool_registry

pytestmark = [pytest.mark.unit]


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
    def _is_evictable(tool_name: str, _tenant_id: str | None = None) -> bool:
        return tool_name == "heavy_tool"

    monkeypatch.setattr(tool_registry, "is_evictable", _is_evictable)
    history = [
        {"role": MessageRole.USER, "content": "show me the rows"},
        {
            "role": MessageRole.TOOL,
            "name": "heavy_tool",
            "tool_call_id": "cache_123",
            "content": "x" * 1500,
        },
        {"role": MessageRole.USER, "content": "now summarize them"},
    ]

    evict_stale_tool_results(history, conversation_id="conv-idempotent")
    after_first = [dict(message) for message in history]
    evict_stale_tool_results(history, conversation_id="conv-idempotent")

    assert history == after_first
    assert history[1]["content"] == (
        "[Evicted heavy_tool result. To re-fetch, call get_cached_result with cache_id='cache_123'.]"
    )
