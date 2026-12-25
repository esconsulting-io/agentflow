"""One-release compatibility for list routes that moved from ``offset`` to ``cursor`` (ES-1039).

Released SDKs and clients still page some of these routes by ``offset``. Until the next release they keep working:
the route accepts ``offset > 0`` when no ``cursor`` is sent and serves that page by SQL ``OFFSET``, waived on
QRY-4/offset under the ``deprecated-offset`` case. The page still carries ``next_cursor``, so a client can switch to
cursors mid-listing. Remove this module and every ``deprecated-offset`` waiver after that release.
"""

from __future__ import annotations

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode

DEPRECATED_OFFSET = "Deprecated; accepted until the next release. Page with cursor (next_cursor) instead."


def legacy_offset(offset: int, cursor: str | None) -> int:
    """The rows to skip for an old client's ``offset`` page; 400 when it is combined with a cursor."""
    if offset > 0 and cursor is not None:
        raise ApiError(400, ErrorCode.LISTING_OFFSET_WITH_CURSOR, "Send either offset or cursor, not both.")
    return offset


def legacy_next_offset(offset: int, cursor: str | None, *, returned: int, has_more: bool) -> int | None:
    """``next_offset`` for a client still paging by offset; null on the last page or when paging by cursor."""
    return offset + returned if cursor is None and has_more and returned > 0 else None
