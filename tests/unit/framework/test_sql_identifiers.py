"""require_sql_identifiers keeps interpolated SQL names to plain, optionally allowlisted identifiers."""

import pytest

from agentflow_core.utils.sql_identifiers import require_sql_identifiers


def test_accepts_plain_identifiers_and_preserves_order() -> None:
    assert require_sql_identifiers(["usage_event_key", "tenant_name", "_x1"]) == (
        "usage_event_key",
        "tenant_name",
        "_x1",
    )


def test_accepts_dict_keys() -> None:
    assert require_sql_identifiers({"a": 1, "b_2": 2}) == ("a", "b_2")


@pytest.mark.parametrize("name", ["", "1col", "Name", "id; DROP TABLE x", "a b", "a.b", 'a"', "col--"])
def test_rejects_non_identifiers(name: str) -> None:
    with pytest.raises(ValueError, match="not a plain lowercase identifier"):
        require_sql_identifiers([name])


def test_rejects_names_outside_the_allowed_set() -> None:
    assert require_sql_identifiers(["skills"], allowed={"skills", "artifacts"}) == ("skills",)
    with pytest.raises(ValueError, match="not in the allowed set"):
        require_sql_identifiers(["agents"], allowed={"skills", "artifacts"})
