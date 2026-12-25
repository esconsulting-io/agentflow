"""Keyset cursors are bound to the listing that issued them."""

import base64

import pytest

from agentflow_core.listing_cursor import decode_keyset_cursor, encode_keyset_cursor, listing_context

_ORDER = "created_at:desc,id:desc"
_FIELDS = ("created_at", "id")


def test_keyset_cursor_round_trips_only_for_its_own_listing_and_order() -> None:
    context = listing_context(tenant="t1", caller="u1", status="queued")
    position = {"created_at": "2026-12-01T00:00:00+00:00", "id": "job-1"}
    cursor = encode_keyset_cursor(position, context=context, order=_ORDER)

    assert decode_keyset_cursor(cursor, context=context, order=_ORDER, fields=_FIELDS) == position
    # Another caller's (or another filter's) listing must not accept the token.
    with pytest.raises(ValueError):
        decode_keyset_cursor(
            cursor, context=listing_context(tenant="t1", caller="u2", status="queued"), order=_ORDER, fields=_FIELDS
        )
    with pytest.raises(ValueError):
        decode_keyset_cursor(cursor, context=context, order="created_at:asc,id:asc", fields=_FIELDS)
    with pytest.raises(ValueError):
        decode_keyset_cursor(cursor + "x", context=context, order=_ORDER, fields=_FIELDS)


def test_listing_context_does_not_carry_the_caller_in_the_cursor() -> None:
    context = listing_context(tenant="tenant-secret", caller="user-secret")
    cursor = encode_keyset_cursor({"id": "1"}, context=context, order="id:asc")

    decoded = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    assert "user-secret" not in decoded
    assert "tenant-secret" not in decoded
