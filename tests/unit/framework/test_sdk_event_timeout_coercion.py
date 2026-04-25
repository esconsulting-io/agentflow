"""Regression: ApprovalRequired.timeout uses Pydantic-native coercion.

`parse_event` previously routed `timeout` through a `_coerce_float` helper that
silently swallowed bad values. Pydantic v2 already coerces None/int/float and
numeric strings; anything genuinely unparseable should now fall through to
RawEvent (consistent with the rest of `parse_event`'s error handling) rather
than be silently dropped.
"""

from __future__ import annotations

import pytest

from agentflow.events import ApprovalRequired, RawEvent, parse_event

pytestmark = [pytest.mark.unit, pytest.mark.regression]


def _approval_payload(timeout):
    return {
        "type": "approval_required",
        "call_id": "call-1",
        "content": {
            "id": "approval-1",
            "tool_name": "send_email",
            "arguments": {"to": "x@example.com"},
            "timeout": timeout,
        },
    }


def test_timeout_none_produces_none():
    event = parse_event(_approval_payload(None))
    assert isinstance(event, ApprovalRequired)
    assert event.timeout is None


def test_timeout_float_passthrough():
    event = parse_event(_approval_payload(30.5))
    assert isinstance(event, ApprovalRequired)
    assert event.timeout == 30.5


def test_timeout_int_coerced_to_float():
    event = parse_event(_approval_payload(60))
    assert isinstance(event, ApprovalRequired)
    assert event.timeout == 60.0
    assert isinstance(event.timeout, float)


def test_timeout_numeric_string_coerced_to_float():
    """Pydantic v2 lax mode coerces numeric strings — replaces `_coerce_float`."""
    event = parse_event(_approval_payload("45"))
    assert isinstance(event, ApprovalRequired)
    assert event.timeout == 45.0
    assert isinstance(event.timeout, float)


def test_timeout_decimal_string_coerced_to_float():
    event = parse_event(_approval_payload("12.5"))
    assert isinstance(event, ApprovalRequired)
    assert event.timeout == 12.5


def test_unparseable_timeout_falls_through_to_raw():
    """A malformed `timeout` (object, garbage string) falls through to RawEvent
    rather than crashing the stream. This preserves the parser's "never raise"
    contract while letting Pydantic surface the bad shape via ValidationError.
    """
    event = parse_event(_approval_payload({"not": "a number"}))
    assert isinstance(event, RawEvent)
    assert event.wire_type == "approval_required"


def test_garbage_string_timeout_falls_through_to_raw():
    event = parse_event(_approval_payload("not-a-number"))
    assert isinstance(event, RawEvent)
    assert event.wire_type == "approval_required"


def test_other_approval_fields_still_parse():
    event = parse_event(_approval_payload(10))
    assert isinstance(event, ApprovalRequired)
    assert event.approval_id == "approval-1"
    assert event.tool == "send_email"
    assert event.arguments == {"to": "x@example.com"}
