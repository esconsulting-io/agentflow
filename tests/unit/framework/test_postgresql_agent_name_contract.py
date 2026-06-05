from __future__ import annotations

import pytest

from framework.database.postgresql import _validate_agent_name

pytestmark = pytest.mark.unit


def test_validate_agent_name_preserves_exact_valid_name() -> None:
    assert _validate_agent_name("Sales Agent") == "Sales Agent"


@pytest.mark.parametrize("value", [" Sales Agent", "Sales Agent ", "", 123, None])
def test_validate_agent_name_rejects_non_exact_names(value: object) -> None:
    with pytest.raises(ValueError, match="Agent name"):
        _validate_agent_name(value)
