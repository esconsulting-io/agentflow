"""The settled/reserved/authorized/cap/remaining amounts an admission balance reports, each with its exact companion."""

from __future__ import annotations

from decimal import Decimal
from typing import TypedDict


class AdmissionBalanceAmounts(TypedDict):
    """Keyword arguments for ``UsageAdmissionBalance``: each legacy amount and its ``*_exact`` companion."""

    settled_usd: Decimal
    settled_usd_exact: Decimal
    reserved_usd: Decimal
    reserved_usd_exact: Decimal
    authorized_usd: Decimal
    authorized_usd_exact: Decimal
    cap_usd: Decimal | None
    cap_usd_exact: Decimal | None
    remaining_usd: Decimal | None
    remaining_usd_exact: Decimal | None


def admission_balance_amounts(
    settled: Decimal, reserved: Decimal, cap: Decimal | None, remaining: Decimal | None
) -> AdmissionBalanceAmounts:
    """The balance amounts; authorized is settled plus reserved, and each exact companion equals its legacy value."""
    authorized = settled + reserved
    return {
        "settled_usd": settled,
        "settled_usd_exact": settled,
        "reserved_usd": reserved,
        "reserved_usd_exact": reserved,
        "authorized_usd": authorized,
        "authorized_usd_exact": authorized,
        "cap_usd": cap,
        "cap_usd_exact": cap,
        "remaining_usd": remaining,
        "remaining_usd_exact": remaining,
    }
