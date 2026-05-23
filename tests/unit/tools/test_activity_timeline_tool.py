import pytest

from framework.exceptions import ToolError
from tools.research.account_research import activity_timeline

pytestmark = pytest.mark.unit


def test_activity_timeline_inputs_accept_exact_contract() -> None:
    types, days, limit = activity_timeline._validate_timeline_inputs(
        types=["email", "meeting"],
        days=60,
        limit=20,
    )

    assert types == ["email", "meeting"]
    assert days == 60
    assert limit == 20


def test_activity_timeline_inputs_reject_unknown_types() -> None:
    with pytest.raises(ToolError, match="Unsupported activity timeline type"):
        activity_timeline._validate_timeline_inputs(types=["email", "call"], days=60, limit=20)


def test_activity_timeline_inputs_reject_unclean_types() -> None:
    with pytest.raises(ToolError, match="Unsupported activity timeline type"):
        activity_timeline._validate_timeline_inputs(types=["Email"], days=60, limit=20)

    with pytest.raises(ToolError, match="Duplicate activity timeline type"):
        activity_timeline._validate_timeline_inputs(types=["email", "email"], days=60, limit=20)


def test_activity_timeline_inputs_reject_non_numeric_bounds() -> None:
    with pytest.raises(ToolError, match="days must be an integer"):
        activity_timeline._validate_timeline_inputs(types=None, days="soon", limit=20)

    with pytest.raises(ToolError, match="limit must be an integer"):
        activity_timeline._validate_timeline_inputs(types=None, days=60, limit=True)


def test_activity_timeline_inputs_reject_out_of_range_bounds() -> None:
    with pytest.raises(ToolError, match="days must be between 1 and 365"):
        activity_timeline._validate_timeline_inputs(types=None, days=0, limit=20)

    with pytest.raises(ToolError, match="limit must be between 1 and 100"):
        activity_timeline._validate_timeline_inputs(types=None, days=60, limit=250)


def test_activity_timeline_requires_exact_record_ids() -> None:
    assert activity_timeline._require_id("acct-1", "account_id") == "acct-1"

    with pytest.raises(ToolError, match="cannot contain surrounding whitespace"):
        activity_timeline._require_id(" acct-1 ", "account_id")
