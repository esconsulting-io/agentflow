"""Exact conversion shared by run caps and spend counters."""

from decimal import Decimal, localcontext

# Integers within Lua's exact range, with the ledger's eight decimal places.
# Reject rather than round. All intermediate arithmetic is checked BEFORE writes.
MAX_UNITS = 2**53 - 1
SCALE = Decimal("100000000")
MAX_COUNTER_USD = Decimal(MAX_UNITS) / SCALE


def usd_units(value: Decimal) -> int:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError("USD must be a finite non-negative Decimal")
    with localcontext(prec=max(32, len(value.as_tuple().digits) + 10)):
        units = value * SCALE
        if units > MAX_UNITS or units != units.to_integral_value():
            raise ValueError("USD exceeds exact authority range or eight decimal places")
        return int(units)
