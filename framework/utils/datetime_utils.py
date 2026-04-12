"""
Datetime utilities for consistent timezone handling.

The codebase has a mix of TIMESTAMP WITHOUT TIME ZONE and TIMESTAMPTZ columns.
Use utc_now_naive() for naive columns and utc_now_aware() for TIMESTAMPTZ.
"""

from datetime import datetime, timezone


def utc_now_naive() -> datetime:
    """Return current UTC time as a naive datetime (no tzinfo).

    Use this for database columns defined as TIMESTAMP WITHOUT TIME ZONE.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_now_aware() -> datetime:
    """Return current UTC time as a timezone-aware datetime.

    Use this for database columns defined as TIMESTAMPTZ / DateTime(timezone=True).
    Mixing naive values into TIMESTAMPTZ columns produces inconsistent comparisons
    with other rows populated via server_default=func.now().
    """
    return datetime.now(timezone.utc)
