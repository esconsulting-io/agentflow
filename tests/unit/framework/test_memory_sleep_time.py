from types import SimpleNamespace

import pytest

from framework.memory.sleep_time import (
    _MAX_TRACKED_CONVERSATIONS,
    _format_parts,
    _lru_touch,
    _schedule_counter,
)

pytestmark = [pytest.mark.unit]


def _part(part_type: str, content: str | None = None):
    return SimpleNamespace(part_type=part_type, content=content)


def test_format_parts_filters_and_windows():
    parts = [
        _part("user", "Hello"),
        _part("tool_request", '{"name": "search"}'),
        _part("tool_response", '{"results": []}'),
        _part("sub_agent_request", "delegate"),
        _part("system_context", "summary"),
        _part("agent", "Here you go"),
        _part("user", None),
    ]
    result = _format_parts(parts)
    assert "user: Hello" in result
    assert "agent: Here you go" in result
    assert "tool_request" not in result
    assert "system_context" not in result
    # None-content part excluded
    assert result.count("user:") == 1


def test_format_parts_keeps_last_20():
    parts = [_part("user", f"msg {i}") for i in range(30)]
    lines = _format_parts(parts).strip().split("\n")
    assert len(lines) == 20
    assert "msg 10" in lines[0]
    assert "msg 29" in lines[-1]


def test_schedule_counter_evicts_at_cap():
    """LRU eviction keeps the dict bounded instead of clearing all entries."""
    _schedule_counter.clear()
    for i in range(_MAX_TRACKED_CONVERSATIONS + 1):
        _schedule_counter[f"c{i}"] = 1

    _lru_touch(_schedule_counter, "new", 1)

    assert len(_schedule_counter) <= _MAX_TRACKED_CONVERSATIONS
    assert "new" in _schedule_counter
    assert "c0" not in _schedule_counter
    _schedule_counter.clear()
