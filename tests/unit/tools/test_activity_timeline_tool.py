import pytest

from framework.exceptions import ToolError
from tools.research.account_research import activity_timeline

pytestmark = pytest.mark.unit


def test_activity_timeline_inputs_clamp_and_normalize() -> None:
    types, days, limit = activity_timeline._normalize_timeline_inputs(
        types=["Email", "meeting", "email"],
        days=0,
        limit=250,
    )

    assert types == ["email", "meeting"]
    assert days == 1
    assert limit == 100


def test_activity_timeline_inputs_reject_unknown_types() -> None:
    with pytest.raises(ToolError, match="Unsupported activity timeline type"):
        activity_timeline._normalize_timeline_inputs(types=["email", "call"], days=60, limit=20)


def test_activity_timeline_inputs_reject_non_numeric_bounds() -> None:
    with pytest.raises(ToolError, match="days must be an integer"):
        activity_timeline._normalize_timeline_inputs(types=None, days="soon", limit=20)

    with pytest.raises(ToolError, match="limit must be an integer"):
        activity_timeline._normalize_timeline_inputs(types=None, days=60, limit=True)
