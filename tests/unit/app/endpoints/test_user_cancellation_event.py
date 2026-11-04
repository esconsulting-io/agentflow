from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.endpoints import cancellation
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _record_and_capture_body(monkeypatch: pytest.MonkeyPatch, cancelled_call_ids: list[str]) -> str:
    write_event = AsyncMock()
    monkeypatch.setattr(cancellation, "write_system_event", write_event)

    written = await cancellation._record_user_cancellation_event(
        conversation_id="conv_cancel_1",
        cancelled_call_ids=cancelled_call_ids,
        scope="run",
        triggered_by_user_id=canonical_test_user_id("auth0|user_1"),
        authority="owner",
        root_call_id="root_1",
    )

    assert written is True
    return write_event.await_args.kwargs["body"]


async def test_cancellation_body_marks_timestamp_as_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    body = await _record_and_capture_body(monkeypatch, ["call_1", "call_2"])

    # The stored timestamp is naive; the replayed body must carry an explicit
    # timezone marker so the model does not read it as local time.
    assert " UTC." in body
    assert "Cancelled call IDs: call_1, call_2." in body


async def test_cancellation_body_omits_call_ids_clause_when_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    body = await _record_and_capture_body(monkeypatch, [])

    assert "Cancelled call IDs" not in body
    assert body.endswith(" UTC.")
