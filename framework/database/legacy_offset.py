"""The only OFFSET left in list queries: one release of compatibility for clients still paging by offset (ES-1039).

Every list read pages by keyset. When an old client sends ``offset > 0`` without a cursor, its route passes that
number down as ``legacy_offset`` and the read applies it here, after its keyset filter and ``ORDER BY``. Remove this
module, its callers' ``legacy_offset`` parameters and the ``deprecated-offset`` QRY-4 case after that release.
"""

from __future__ import annotations

from typing import Any, TypeVar

from sqlalchemy import Select

_S = TypeVar("_S", bound=Select[Any])


def with_legacy_offset(stmt: _S, legacy_offset: int) -> _S:
    """``stmt`` skipping ``legacy_offset`` rows (a no-op at 0)."""
    if legacy_offset <= 0:
        return stmt
    # allow[QRY-4/offset:deprecated-offset]: old clients' offset pages, until the release after ES-1039
    return stmt.offset(legacy_offset)


def legacy_offset_sql(legacy_offset: int) -> str:
    """The SQL text to append after ``LIMIT :limit`` (binding ``:legacy_offset``), or "" at 0."""
    if legacy_offset <= 0:
        return ""
    # allow[QRY-4/offset:deprecated-offset]: old clients' offset pages, until the release after ES-1039
    return " OFFSET :legacy_offset"
