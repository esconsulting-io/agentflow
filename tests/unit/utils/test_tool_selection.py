from __future__ import annotations

import pytest

from framework.utils.tool_selection import normalize_selected_tools_override

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_normalize_selected_tools_override_preserves_defaults_for_empty_lists():
    assert normalize_selected_tools_override(None) is None
    assert normalize_selected_tools_override([]) is None
    assert normalize_selected_tools_override([" ", ""]) is None


def test_normalize_selected_tools_override_trims_nonempty_lists():
    assert normalize_selected_tools_override([" calendar.search ", "", "records.search"]) == [
        "calendar.search",
        "records.search",
    ]


def test_normalize_selected_tools_override_strict_mode_rejects_malformed_values():
    with pytest.raises(ValueError, match="list of strings"):
        normalize_selected_tools_override("calendar.search", strict=True)

    with pytest.raises(ValueError, match="entries must be strings"):
        normalize_selected_tools_override(["calendar.search", 123], strict=True)
