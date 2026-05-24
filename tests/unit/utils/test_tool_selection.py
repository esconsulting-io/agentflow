from __future__ import annotations

import pytest

from framework.utils.tool_selection import SELECTED_TOOLS_MAX_ITEMS, validate_selected_tools_override

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_validate_selected_tools_override_preserves_defaults_for_empty_lists():
    assert validate_selected_tools_override(None) is None
    assert validate_selected_tools_override([]) is None


def test_validate_selected_tools_override_preserves_exact_nonempty_lists():
    assert validate_selected_tools_override(["calendar.search", "records.search"]) == [
        "calendar.search",
        "records.search",
    ]


def test_validate_selected_tools_override_rejects_malformed_values():
    with pytest.raises(ValueError, match="list of strings"):
        validate_selected_tools_override("calendar.search")

    with pytest.raises(ValueError, match="entries must be strings"):
        validate_selected_tools_override(["calendar.search", 123])

    with pytest.raises(ValueError, match="cannot contain empty values"):
        validate_selected_tools_override(["calendar.search", ""])

    with pytest.raises(ValueError, match="cannot include leading or trailing whitespace"):
        validate_selected_tools_override([" calendar.search "])


def test_validate_selected_tools_override_accepts_main_agent_surface():
    tools = [f"tool-{i}" for i in range(57)]
    assert validate_selected_tools_override(tools) == tools


def test_validate_selected_tools_override_accepts_cap_boundary():
    tools = [f"tool-{i}" for i in range(SELECTED_TOOLS_MAX_ITEMS)]
    assert validate_selected_tools_override(tools) == tools


def test_validate_selected_tools_override_rejects_oversized_lists():
    tools = [f"tool-{i}" for i in range(SELECTED_TOOLS_MAX_ITEMS + 1)]
    with pytest.raises(ValueError, match=f"cannot contain more than {SELECTED_TOOLS_MAX_ITEMS} entries"):
        validate_selected_tools_override(tools)
