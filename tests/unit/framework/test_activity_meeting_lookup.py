from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
import pytest

from app.endpoints import activity
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.services import activity_timeline_service
from framework.services.graphql_client import GraphQLClientError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test-user"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _test_credentials() -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-token")


@pytest.mark.asyncio
async def test_fetch_meeting_attendees_with_fallback_uses_batch_when_available(monkeypatch):
    expected = {"m1": {"a@example.com"}}
    batch_mock = AsyncMock(return_value=expected)
    single_mock = AsyncMock(return_value=set())

    monkeypatch.setattr(activity_timeline_service, "_fetch_meeting_attendees_batch", batch_mock)
    monkeypatch.setattr(activity_timeline_service, "_fetch_meeting_attendee_emails", single_mock)

    result = await activity_timeline_service._fetch_meeting_attendees_with_fallback(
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

    async def fake_single(*, client, meeting_uuid, bearer_token):  # noqa: ARG001
        if meeting_uuid == "m2":
            raise RuntimeError("detail failed")
        return {"m1@example.com"} if meeting_uuid == "m1" else set()

    single_mock = AsyncMock(side_effect=fake_single)
    monkeypatch.setattr(activity_timeline_service, "_fetch_meeting_attendees_batch", batch_mock)
    monkeypatch.setattr(activity_timeline_service, "_fetch_meeting_attendee_emails", single_mock)

    result = await activity_timeline_service._fetch_meeting_attendees_with_fallback(
        client=object(),
        meeting_uuids=["m1", "m2"],
        bearer_token="token",
    )

    assert result == {"m1": {"m1@example.com"}}
    batch_mock.assert_awaited_once()
    assert single_mock.await_count == 2


@pytest.mark.asyncio
async def test_query_activity_timeline_requires_exactly_one_scope():
    with pytest.raises(HTTPException) as exc_info:
        await activity.query_activity_timeline(
            activity.ActivityQueryRequest(types=["email"]),
            _current_user=_test_user(),
            credentials=_test_credentials(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Provide exactly one of account_id or contact_id"


@pytest.mark.asyncio
async def test_query_activity_timeline_rejects_both_scopes():
    with pytest.raises(HTTPException) as exc_info:
        await activity.query_activity_timeline(
            activity.ActivityQueryRequest(account_id="acc_1", contact_id="con_1", types=["email"]),
            _current_user=_test_user(),
            credentials=_test_credentials(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Provide exactly one of account_id or contact_id"


def test_activity_query_request_rejects_padded_scope_ids() -> None:
    with pytest.raises(ValidationError, match="account_id cannot include leading or trailing whitespace"):
        activity.ActivityQueryRequest(account_id=" acc_1 ", types=["email"])

    with pytest.raises(ValidationError, match="contact_id cannot include leading or trailing whitespace"):
        activity.ActivityQueryRequest(contact_id=" con_1 ", types=["email"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested_types", "expected_query_names", "expected_item_types"),
    [
        (["email"], ["SearchSynclyEmails"], {"email"}),
        (["meeting"], ["SearchSynclyMeetings", "MeetingsByUuids"], {"meeting"}),
        (["email", "meeting"], ["SearchSynclyEmails", "SearchSynclyMeetings", "MeetingsByUuids"], {"email", "meeting"}),
    ],
)
async def test_query_activity_timeline_scopes_requested_types_to_account(
    monkeypatch,
    requested_types,
    expected_query_names,
    expected_item_types,
):
    execute_calls: list[tuple[str, dict]] = []

    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):
        assert profile == "default"
        assert bearer_token_override == "test-token"
        assert idempotent is True
        execute_calls.append((name, variables))

        if name == "SearchSynclyEmails":
            assert variables["input"]["accountId"] == "acc_1"
            return {
                "searchSynclyEmails": {
                    "data": [
                        {
                            "emailId": "msg_1",
                            "messageTimestamp": "2026-03-01T12:00:00Z",
                            "subject": "Kickoff",
                            "direction": "OUTBOUND",
                            "from": [{"email": "rep@example.com"}],
                            "to": [{"email": "contact@example.com"}],
                        }
                    ],
                    "pagination": {"total": 1},
                }
            }

        if name == "SearchSynclyMeetings":
            assert variables["input"]["accountId"] == "acc_1"
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {
                            "uuid": "mtg_1",
                            "meetingId": "mtg_1",
                            "name": "Quarterly Review",
                            "startDateTime": "2026-03-02T15:00:00Z",
                            "endDateTime": "2026-03-02T15:30:00Z",
                        }
                    ]
                }
            }

        if name == "MeetingsByUuids":
            assert variables["uuids"] == ["mtg_1"]
            return {
                "meetingsByUuids": [
                    {
                        "uuid": "mtg_1",
                        "attendees": [{"email": "contact@example.com"}],
                    }
                ]
            }

        raise AssertionError(f"Unexpected GraphQL operation {name}")

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    result = await activity.query_activity_timeline(
        activity.ActivityQueryRequest(account_id="acc_1", types=requested_types),
        _current_user=_test_user(),
        credentials=_test_credentials(),
    )

    assert [name for name, _variables in execute_calls] == expected_query_names
    assert {item.type for item in result} == expected_item_types


@pytest.mark.asyncio
async def test_query_activity_timeline_sorts_mixed_naive_and_aware_timestamps(monkeypatch):
    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):
        assert profile == "default"
        assert bearer_token_override == "test-token"
        assert idempotent is True

        if name == "SearchSynclyEmails":
            assert variables["input"]["accountId"] == "acc_1"
            return {
                "searchSynclyEmails": {
                    "data": [
                        {
                            "emailId": "msg_1",
                            "messageTimestamp": "2026-03-03T12:00:00",
                            "subject": "Naive timestamp email",
                            "direction": "OUTBOUND",
                            "from": [{"email": "rep@example.com"}],
                            "to": [{"email": "contact@example.com"}],
                        }
                    ],
                    "pagination": {"total": 1},
                }
            }

        if name == "SearchSynclyMeetings":
            assert variables["input"]["accountId"] == "acc_1"
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {
                            "uuid": "mtg_1",
                            "meetingId": "mtg_1",
                            "name": "Aware timestamp meeting",
                            "startDateTime": "2026-03-02T15:00:00Z",
                            "endDateTime": "2026-03-02T15:30:00Z",
                        }
                    ]
                }
            }

        if name == "MeetingsByUuids":
            return {
                "meetingsByUuids": [
                    {"uuid": "mtg_1", "attendees": [{"email": "contact@example.com"}]},
                ]
            }

        raise AssertionError(f"Unexpected GraphQL operation {name}")

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    result = await activity.query_activity_timeline(
        activity.ActivityQueryRequest(account_id="acc_1", types=["email", "meeting"]),
        _current_user=_test_user(),
        credentials=_test_credentials(),
    )

    assert [item.id for item in result] == ["msg_1", "mtg_1"]


@pytest.mark.asyncio
async def test_query_activity_timeline_fetches_meetings_for_single_account(monkeypatch):
    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):
        assert profile == "default"
        assert bearer_token_override == "test-token"
        assert idempotent is True

        if name == "SearchSynclyMeetings":
            assert variables["input"]["accountId"] == "acc_1"
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {
                            "uuid": "mtg_1",
                            "meetingId": "mtg_1",
                            "name": "Quarterly Review",
                            "startDateTime": "2026-03-03T15:00:00Z",
                            "endDateTime": "2026-03-03T15:30:00Z",
                        },
                        {
                            "uuid": "mtg_2",
                            "meetingId": "mtg_2",
                            "name": "Renewal Planning",
                            "startDateTime": "2026-03-01T15:00:00Z",
                            "endDateTime": "2026-03-01T15:30:00Z",
                        },
                    ]
                }
            }

        if name == "MeetingsByUuids":
            assert variables["uuids"] == ["mtg_1", "mtg_2"]
            return {
                "meetingsByUuids": [
                    {"uuid": "mtg_1", "attendees": [{"email": "one@example.com"}]},
                    {"uuid": "mtg_2", "attendees": [{"email": "two@example.com"}]},
                ]
            }

        raise AssertionError(f"Unexpected GraphQL operation {name}")

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    result = await activity.query_activity_timeline(
        activity.ActivityQueryRequest(account_id="acc_1", types=["meeting"]),
        _current_user=_test_user(),
        credentials=_test_credentials(),
    )

    assert [item.id for item in result] == ["mtg_1", "mtg_2"]


@pytest.mark.asyncio
async def test_query_activity_timeline_raises_when_requested_domain_fails_without_results(monkeypatch):
    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):  # noqa: ARG001
        assert profile == "default"
        assert bearer_token_override == "test-token"
        assert idempotent is True

        if name == "SearchSynclyEmails":
            raise RuntimeError("email backend unavailable")

        if name == "SearchSynclyMeetings":
            return {"searchSynclyMeetings": {"data": []}}

        if name == "MeetingsByUuids":
            return {"meetingsByUuids": []}

        raise AssertionError(f"Unexpected GraphQL operation {name}")

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    with pytest.raises(HTTPException) as exc_info:
        await activity.query_activity_timeline(
            activity.ActivityQueryRequest(account_id="acc_1", types=["email", "meeting"]),
            _current_user=_test_user(),
            credentials=_test_credentials(),
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Syncly activity timeline integration returned an invalid response."


@pytest.mark.asyncio
async def test_query_activity_timeline_reports_graphql_dependency_unavailable_without_internal_error(
    monkeypatch, caplog
):
    client = SimpleNamespace(
        execute=AsyncMock(
            side_effect=GraphQLClientError(
                "All connection attempts failed; password=top-secret",
                attempts=3,
            )
        )
    )
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    with pytest.raises(HTTPException) as exc_info:
        await activity.query_activity_timeline(
            activity.ActivityQueryRequest(account_id="acc_1", types=["email"]),
            _current_user=_test_user(),
            credentials=_test_credentials(),
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Syncly activity timeline integration is unavailable."
    assert "graphql_client" not in exc_info.value.detail
    assert "top-secret" not in exc_info.value.detail
    assert "top-secret" not in caplog.text
    assert "password=[REDACTED]" in caplog.text


@pytest.mark.asyncio
async def test_query_activity_timeline_resolves_salesforce_account_id(monkeypatch):
    resolved_account_id = "f6cd7aa1-301f-49fb-b8f4-021c8afa8ed5"

    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):
        assert profile == "default"
        assert bearer_token_override == "test-token"
        assert idempotent is True

        if name == "ResolveSynclyAccountId":
            assert variables["input"]["filters"] == {
                "bool": {
                    "should": [
                        {"term": {"externalIds.salesforce": "001O200000Q4yJOIAZ"}},
                    ],
                    "minimum_should_match": 1,
                }
            }
            return {
                "searchSynclyAccounts": {
                    "data": [{"accountId": resolved_account_id}],
                }
            }

        if name == "SearchSynclyEmails":
            assert variables["input"]["accountId"] == resolved_account_id
            return {"searchSynclyEmails": {"data": [], "pagination": {"total": 0}}}

        if name == "SearchSynclyMeetings":
            assert variables["input"]["accountId"] == resolved_account_id
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {
                            "uuid": "mtg_1",
                            "meetingId": "mtg_1",
                            "name": "Quarterly Review",
                            "startDateTime": "2026-03-03T15:00:00Z",
                            "endDateTime": "2026-03-03T15:30:00Z",
                        }
                    ]
                }
            }

        if name == "MeetingsByUuids":
            return {
                "meetingsByUuids": [
                    {"uuid": "mtg_1", "attendees": [{"email": "one@example.com"}]},
                ]
            }

        raise AssertionError(f"Unexpected GraphQL operation {name}")

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    result = await activity.query_activity_timeline(
        activity.ActivityQueryRequest(
            account_id="001O200000Q4yJOIAZ",
            types=["email", "meeting"],
        ),
        _current_user=_test_user(),
        credentials=_test_credentials(),
    )

    assert [item.id for item in result] == ["mtg_1"]


@pytest.mark.asyncio
async def test_query_activity_timeline_rejects_unknown_salesforce_account_id(monkeypatch):
    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):  # noqa: ARG001
        assert name == "ResolveSynclyAccountId"
        assert idempotent is True
        return {"searchSynclyAccounts": {"data": []}}

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    with pytest.raises(HTTPException) as exc_info:
        await activity.query_activity_timeline(
            activity.ActivityQueryRequest(account_id="001O200000Q4yJOIAZ", types=["meeting"]),
            _current_user=_test_user(),
            credentials=_test_credentials(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Account '001O200000Q4yJOIAZ' not found"


@pytest.mark.asyncio
async def test_query_activity_timeline_raises_when_account_scope_resolution_fails(monkeypatch):
    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):  # noqa: ARG001
        assert name == "ResolveSynclyAccountId"
        assert idempotent is True
        raise RuntimeError("graphql unavailable")

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    with pytest.raises(HTTPException) as exc_info:
        await activity.query_activity_timeline(
            activity.ActivityQueryRequest(account_id="001O200000Q4yJOIAZ", types=["meeting"]),
            _current_user=_test_user(),
            credentials=_test_credentials(),
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Syncly activity timeline integration returned an invalid response."


@pytest.mark.asyncio
async def test_query_activity_timeline_contact_scope_resolves_email(monkeypatch):
    execute_calls: list[tuple[str, dict]] = []

    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):  # noqa: ARG001
        assert idempotent is True
        execute_calls.append((name, variables))

        if name == "GetSynclyContact":
            assert variables["contactId"] == "con_1"
            return {
                "synclyContact": {
                    "email": "jane@acme.com",
                    "accountId": "acc_1",
                }
            }

        if name == "SearchSynclyEmails":
            return {
                "searchSynclyEmails": {
                    "data": [
                        {
                            "emailId": "msg_1",
                            "messageTimestamp": "2026-03-01T12:00:00Z",
                            "subject": "Hello",
                            "direction": "OUTBOUND",
                            "from": [{"email": "rep@example.com"}],
                            "to": [{"email": "jane@acme.com"}],
                        }
                    ],
                    "pagination": {"total": 1},
                }
            }

        if name == "SearchSynclyMeetings":
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {
                            "uuid": "mtg_1",
                            "name": "Sync",
                            "startDateTime": "2026-03-02T15:00:00Z",
                            "endDateTime": "2026-03-02T15:30:00Z",
                        }
                    ]
                }
            }

        if name == "MeetingsByUuids":
            return {
                "meetingsByUuids": [
                    {"uuid": "mtg_1", "attendees": [{"email": "jane@acme.com"}]},
                ]
            }

        raise AssertionError(f"Unexpected operation {name}")

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    result = await activity.query_activity_timeline(
        activity.ActivityQueryRequest(contact_id="con_1", types=["email", "meeting"]),
        _current_user=_test_user(),
        credentials=_test_credentials(),
    )

    operation_names = [name for name, _vars in execute_calls]
    assert "GetSynclyContact" in operation_names
    assert {item.type for item in result} == {"email", "meeting"}


@pytest.mark.asyncio
async def test_query_activity_timeline_contact_scope_filters_meetings_by_attendee(monkeypatch):
    async def fake_execute(name, _query, *, variables, profile, bearer_token_override, idempotent):  # noqa: ARG001
        assert idempotent is True
        if name == "GetSynclyContact":
            return {"synclyContact": {"email": "jane@acme.com", "accountId": "acc_1"}}

        if name == "SearchSynclyEmails":
            return {"searchSynclyEmails": {"data": [], "pagination": {"total": 0}}}

        if name == "SearchSynclyMeetings":
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {
                            "uuid": "mtg_keep",
                            "name": "With Jane",
                            "startDateTime": "2026-03-02T15:00:00Z",
                            "endDateTime": "2026-03-02T15:30:00Z",
                        },
                        {
                            "uuid": "mtg_drop",
                            "name": "Internal Only",
                            "startDateTime": "2026-03-01T10:00:00Z",
                            "endDateTime": "2026-03-01T10:30:00Z",
                        },
                    ]
                }
            }

        if name == "MeetingsByUuids":
            return {
                "meetingsByUuids": [
                    {"uuid": "mtg_keep", "attendees": [{"email": "jane@acme.com"}, {"email": "rep@example.com"}]},
                    {"uuid": "mtg_drop", "attendees": [{"email": "rep@example.com"}]},
                ]
            }

        raise AssertionError(f"Unexpected operation {name}")

    client = SimpleNamespace(execute=AsyncMock(side_effect=fake_execute))
    monkeypatch.setattr(activity, "get_graphql_client", AsyncMock(return_value=client))

    result = await activity.query_activity_timeline(
        activity.ActivityQueryRequest(contact_id="con_1", types=["meeting"]),
        _current_user=_test_user(),
        credentials=_test_credentials(),
    )

    assert len(result) == 1
    assert result[0].id == "mtg_keep"
