"""Pure-function unit tests for ``framework.agents.hydration_retention``.

The integration tests in ``tests/integration/agents/test_hydration_retention.py``
exercise ``evict_stale_tool_results`` against a real conversation. This file
covers the small helper(s) whose behavior is decoupled from any framework
state.
"""

import pytest

from framework.agents.hydration_retention import _build_stub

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
