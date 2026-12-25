"""Row counts from DML run through ``AsyncSession.execute``.

SQLAlchemy's ``AsyncSession.execute`` stubs return ``Result[Any]`` for every statement that is not typed as returning
rows, including ``text()`` UPDATE and DELETE. At runtime the object is a ``CursorResult``, which carries ``rowcount``.
:func:`affected_rows` narrows to that shape with a structural check instead of trusting an unchecked attribute.
"""

from __future__ import annotations

from typing import Protocol

from typing_extensions import TypeIs


class RowCountResult(Protocol):
    """The part of ``CursorResult`` a DML caller reads."""

    @property
    def rowcount(self) -> int: ...


def _has_rowcount(result: object) -> TypeIs[RowCountResult]:
    return hasattr(result, "rowcount")


def affected_rows(result: object) -> int:
    """Return ``result.rowcount`` for a DML statement's result; raise if the result carries no row count."""
    if not _has_rowcount(result):
        raise TypeError(f"{type(result).__name__} has no rowcount; only DML results report affected rows")
    return result.rowcount


__all__ = ["RowCountResult", "affected_rows"]
