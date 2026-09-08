"""Reject inexact monetary inputs before any authority I/O."""

from decimal import Decimal

import pytest

from framework.budget.funder_authority import MAX_UNITS, usd_units


@pytest.mark.parametrize(
    "value",
    [
        0.1,
        "1",
        1,
        True,
        None,
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-1"),
        Decimal("0.000000001"),
        Decimal("90071992.54740992"),
    ],
)
def test_money_rejects_lossy_or_out_of_range_values(value):
    with pytest.raises(ValueError):
        usd_units(value)


def test_money_retains_all_eight_places():
    assert usd_units(Decimal("0.2174073")) == 21740730
    assert usd_units(Decimal("90071992.54740991")) == MAX_UNITS
