"""
Datetime utilities for consistent timezone handling.

Database columns are typically TIMESTAMP WITHOUT TIME ZONE (naive),
so we need to strip timezone info when storing UTC times.
"""

from datetime import datetime, timezone


def utc_now_naive() -> datetime:
    """Return current UTC time as a naive datetime (no tzinfo).
    
    Use this for database columns defined as TIMESTAMP WITHOUT TIME ZONE.
    The returned datetime represents UTC time but has no tzinfo attached,
    making it compatible with PostgreSQL's TIMESTAMP WITHOUT TIME ZONE columns.
    
    Returns:
        datetime: Current UTC time without timezone info
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)
