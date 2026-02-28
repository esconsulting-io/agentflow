from unittest.mock import AsyncMock

import pytest

from app.endpoints import activity


@pytest.mark.asyncio
async def test_fetch_meeting_attendees_with_fallback_uses_batch_when_available(monkeypatch):
    expected = {"m1": {"a@example.com"}}
    batch_mock = AsyncMock(return_value=expected)
    single_mock = AsyncMock(return_value=set())

    monkeypatch.setattr(activity, "_fetch_meeting_attendees_batch", batch_mock)
    monkeypatch.setattr(activity, "_fetch_meeting_attendee_emails", single_mock)

    result = await activity._fetch_meeting_attendees_with_fallback(
        client=object(),
        meeting_uuids=["m1"],
        bearer_token="token",
    )

    assert result == expected
    batch_mock.assert_awaited_once()
    single_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_meeting_attendees_with_fallback_degrades_per_meeting(monkeypatch):
    batch_mock = AsyncMock(side_effect=RuntimeError("batch failed"))

    async def fake_single(*, client, meeting_uuid, bearer_token):
        if meeting_uuid == "m2":
            raise RuntimeError("detail failed")
        return {"m1@example.com"} if meeting_uuid == "m1" else set()

    single_mock = AsyncMock(side_effect=fake_single)
    monkeypatch.setattr(activity, "_fetch_meeting_attendees_batch", batch_mock)
    monkeypatch.setattr(activity, "_fetch_meeting_attendee_emails", single_mock)

    result = await activity._fetch_meeting_attendees_with_fallback(
        client=object(),
        meeting_uuids=["m1", "m2"],
        bearer_token="token",
    )

    assert result == {"m1": {"m1@example.com"}}
    batch_mock.assert_awaited_once()
    assert single_mock.await_count == 2
