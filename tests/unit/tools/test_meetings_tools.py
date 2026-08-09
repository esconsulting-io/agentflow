"""Unit coverage for public meeting-tool contracts."""

import json

import pytest

from framework.context.tool_context import (
    build_internal_proxy_principal,
    build_service_principal,
    clear_context,
    set_auth_principal,
    set_tenant_context,
)
from framework.exceptions import ToolError
from framework.llm.batch_service import BatchLLMService
from framework.llm.litellm_service import LiteLLMService
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory
from tools.meetings import meetings_tools, transcript_summary

_EFFECTIVE_MODEL = "openai/gpt-5.4-mini-effective"
_CONFIGURED_OUTPUT = {
    "summary": "Acme approved the renewal.",
    "risks": [{"description": "Legal review remains open.", "severity": "medium"}],
}


@pytest.fixture(autouse=True)
def _clear_tool_context():
    clear_context()
    yield
    clear_context()


def _set_calendar_user(user_id: str = canonical_test_user_id("auth0|calendar-user")) -> None:
    set_full_context_fixture(
        bearer_token="token-123",
        tenant_id="tenant-a",
        user_id=user_id,
    )


def _empty_meeting_search_response() -> dict:
    return {"searchSynclyMeetings": {"data": [], "pagination": {"total": 0}}}


def _register_transcript_summary_provider(
    monkeypatch,
    service_registry,
    content: object = _CONFIGURED_OUTPUT,
) -> list[dict]:
    service = LiteLLMService.__new__(LiteLLMService)
    service.default_model = "openai/gpt-5.4-mini"
    service.enable_cost_tracking = False
    calls: list[dict] = []

    async def fake_create_chat_completion(**kwargs):
        calls.append(kwargs)
        response_content = content if isinstance(content, str) else json.dumps(content)
        return {"choices": [{"message": {"content": response_content}}], "model": _EFFECTIVE_MODEL}

    monkeypatch.setattr(service, "create_chat_completion", fake_create_chat_completion)
    service_registry.register("batch_service", BatchLLMService(service))
    return calls


def _meeting_with_transcripts(meeting_uuid: str, transcripts: list[dict], **details) -> dict:
    return {"uuid": meeting_uuid, "transcripts": transcripts, **details}


def _record_transcript_graphql(
    monkeypatch,
    meeting: dict,
    *,
    save: bool = False,
    save_error: Exception | None = None,
) -> tuple[list[str], list[dict]]:
    operations: list[str] = []
    saved_inputs: list[dict] = []

    async def fake_execute_graphql(operation_name, _query, variables, **_kwargs):
        operations.append(operation_name)
        if operation_name == "MeetingWithTranscript":
            return {"meeting": meeting}
        if operation_name == "SaveTranscriptSummary":
            saved_inputs.append(variables["input"])
            if save_error is not None:
                raise save_error
            if save:
                return {"saveTranscriptSummary": {"success": True, "meetingUuid": variables["input"]["meetingUuid"]}}
        raise AssertionError(f"Unexpected GraphQL operation: {operation_name}")

    monkeypatch.setattr(transcript_summary, "execute_graphql", fake_execute_graphql)
    return operations, saved_inputs


async def _run_transcript_summary_tool(arguments: dict) -> list:
    return [
        event
        async for event in meetings_tools.get_transcript_summary.get().run(
            input=arguments,
            runtime=build_tool_runtime_context(
                call_id=RealTestDataFactory.create_unique_id("transcript_summary_call"),
                tenant_id="tenant-a",
                user_id=canonical_test_user_id("auth0|transcript-summary-user"),
            ),
            stream=False,
            verbose=False,
        )
    ]


def _terminal_result(events: list) -> dict:
    end_events = [event for event in events if event.type == EventType.END]
    assert len(end_events) == 1
    assert not any(event.type == EventType.ERROR for event in events)
    return end_events[0].content["result"]


def _terminal_error(events: list) -> dict:
    error_events = [event for event in events if event.type == EventType.ERROR]
    assert len(error_events) == 1
    assert not any(event.type == EventType.END for event in events)
    return error_events[0].content


def test_format_meeting_includes_all_attendees_and_statuses():
    attendees = [
        {
            "email": f"attendee-{index}@example.com",
            "name": f"Attendee {index}",
            "isInternal": False,
            "responseStatus": "accepted",
        }
        for index in range(15)
    ]
    meeting = {
        "uuid": "meeting-1",
        "name": "Customer Sync",
        "startDateTime": "2026-05-20T09:00:00+00:00",
        "endDateTime": "2026-05-20T09:30:00+00:00",
        "attendees": attendees,
    }

    formatted = meetings_tools._format_meeting(meeting)

    assert formatted["attendees_count"] == 15
    assert len(formatted["attendees"]) == 15
    assert formatted["attendees"][-1] == {
        "name": "Attendee 14",
        "email": "attendee-14@example.com",
        "internal": False,
        "responseStatus": "accepted",
    }


def test_format_meeting_preserves_meeting_purpose_for_calendar_colors():
    meeting = {
        "uuid": "meeting-1",
        "name": "Customer Sync",
        "startDateTime": "2026-05-20T09:00:00+00:00",
        "endDateTime": "2026-05-20T09:30:00+00:00",
        "customFields": {
            "meeting_purpose": {
                "value": "qbr",
                "label": "QBR",
                "color": "#2563EB",
            },
            "private_notes": {"value": "not for the calendar artifact"},
        },
    }

    formatted = meetings_tools._format_meeting(meeting)

    assert formatted["customFields"] == {
        "meeting_purpose": {
            "value": "qbr",
            "label": "QBR",
            "color": "#2563EB",
        }
    }


@pytest.mark.parametrize(
    "custom_fields",
    [
        "unexpected non-dict payload",
        {"meeting_purpose": None},
        {"meeting_purpose": "customer"},
        {"meeting_purpose": {"label": "Customer", "color": "#059669"}},
    ],
)
def test_format_meeting_ignores_malformed_meeting_purpose(custom_fields):
    meeting = {
        "uuid": "meeting-1",
        "name": "Customer Sync",
        "startDateTime": "2026-05-20T09:00:00+00:00",
        "endDateTime": "2026-05-20T09:30:00+00:00",
        "customFields": custom_fields,
    }

    formatted = meetings_tools._format_meeting(meeting)

    assert "customFields" not in formatted


def test_restore_search_context_merges_meeting_purpose_custom_field():
    purpose = {"value": "customer", "label": "Customer", "color": "#059669"}
    original_meeting_1 = {
        "uuid": "meeting-1",
        "customFields": {
            "other_field": {"value": "keep this on the raw detail row"},
        },
    }
    meetings = [
        original_meeting_1,
        {
            "uuid": "meeting-2",
            "customFields": "unexpected non-dict payload",
        },
        {
            "uuid": "meeting-3",
            "customFields": {"meeting_purpose": None},
        },
        {
            "uuid": "meeting-4",
            "accounts": [],
        },
        {
            "uuid": "meeting-5",
        },
    ]
    original_non_dict_custom_fields = meetings[1]["customFields"]

    restored = meetings_tools._restore_search_context(
        meetings,
        {
            "meeting-1": {
                "accounts": [{"accountId": "acct-1", "accountName": "Acme"}],
                "customFields": {"meeting_purpose": purpose},
            },
            "meeting-2": {"customFields": {"meeting_purpose": purpose}},
            "meeting-3": {"customFields": {"meeting_purpose": purpose}},
            "meeting-4": {"accounts": [{"accountId": "acct-2", "accountName": "Beta"}]},
            "meeting-5": {"customFields": {"meeting_purpose": purpose}},
        },
    )

    assert restored[0] is not original_meeting_1
    assert restored[0]["customFields"] is not original_meeting_1["customFields"]
    assert "accounts" not in original_meeting_1
    assert original_meeting_1["customFields"] == {"other_field": {"value": "keep this on the raw detail row"}}
    assert restored[0]["accounts"] == [{"accountId": "acct-1", "accountName": "Acme"}]
    assert restored[0]["customFields"] == {
        "meeting_purpose": purpose,
        "other_field": {"value": "keep this on the raw detail row"},
    }
    assert restored[0]["customFields"]["meeting_purpose"] is not purpose
    assert original_non_dict_custom_fields == "unexpected non-dict payload"
    assert restored[1]["customFields"] == "unexpected non-dict payload"
    assert restored[2]["customFields"] == {"meeting_purpose": None}
    assert restored[3]["accounts"] == []
    assert restored[4]["customFields"] == {"meeting_purpose": purpose}
    assert restored[4]["customFields"]["meeting_purpose"] is not purpose


def test_restore_search_context_preserves_existing_detail_meeting_purpose():
    search_purpose = {"value": "customer", "label": "Customer", "color": "#059669"}
    detail_purpose = {"value": "internal", "label": "Internal", "color": "#7C3AED"}
    meetings = [{"uuid": "meeting-1", "customFields": {"meeting_purpose": detail_purpose}}]

    restored = meetings_tools._restore_search_context(
        meetings,
        {"meeting-1": {"customFields": {"meeting_purpose": search_purpose}}},
    )

    assert restored[0]["customFields"] == {"meeting_purpose": detail_purpose}
    assert meetings[0]["customFields"] == {"meeting_purpose": detail_purpose}


def test_restore_search_context_preserves_existing_non_list_detail_accounts():
    detail_accounts = {"unexpected": "shape"}
    meetings = [{"uuid": "meeting-1", "accounts": detail_accounts}]

    restored = meetings_tools._restore_search_context(
        meetings,
        {"meeting-1": {"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]}},
    )

    assert restored[0]["accounts"] == detail_accounts
    assert meetings[0]["accounts"] == detail_accounts


@pytest.mark.parametrize("persist", [False, True])
@pytest.mark.asyncio
async def test_configured_transcript_summary_runs_public_provider_path(
    monkeypatch,
    isolated_service_registry,
    persist,
):
    meeting_uuid = RealTestDataFactory.create_unique_id("meeting")
    first_transcript_uuid = RealTestDataFactory.create_unique_id("transcript")
    selected_transcript_uuid = RealTestDataFactory.create_unique_id("transcript")
    provider_calls = _register_transcript_summary_provider(monkeypatch, isolated_service_registry)
    meeting = _meeting_with_transcripts(
        meeting_uuid,
        [
            {
                "uuid": first_transcript_uuid,
                "meetingId": meeting_uuid,
                "raw": "First transcript: the renewal was rejected.",
            },
            {
                "uuid": selected_transcript_uuid,
                "meetingId": meeting_uuid,
                "botId": "recall-bot-selected",
                "raw": "Selected transcript: Acme approved the renewal.",
            },
        ],
        name="Acme renewal",
    )
    graphql_operations, saved_inputs = _record_transcript_graphql(
        monkeypatch,
        meeting,
        save=persist,
    )
    generation_config = {
        "model": "openai/gpt-5.4-mini",
        "temperature": 1.0,
        "max_tokens": 2048,
        "reasoning_effort": "high",
        "top_p": 0.9,
        "frequency_penalty": -0.25,
        "presence_penalty": 1.0,
    }

    events = await _run_transcript_summary_tool(
        {
            "meeting_uuid": meeting_uuid,
            "mode": "configured",
            "transcript_uuid": selected_transcript_uuid,
            "requested_sections": ["summary", "risks"],
            "additional_instructions": "Use Acme's corrected legal name.",
            "llm_config": generation_config,
            "meeting_context": {
                "provider_transcript_id": "provider-transcript-selected",
                "linked_accounts": [
                    {
                        "account_id": "acct-acme",
                        "account_name": "Acme Corporation",
                        "contacts": [{"full_name": "Lisa Patel", "email": "lisa@example.com"}],
                    }
                ],
            },
            "persist": persist,
        }
    )

    assert set(graphql_operations) == {
        "MeetingWithTranscript",
        *(["SaveTranscriptSummary"] if persist else []),
    }
    assert len(provider_calls) == 1
    provider_request = provider_calls[0]
    messages = provider_request["messages"]
    user_content = next(message["content"] for message in messages if message["role"] == "user")
    assert "Selected transcript: Acme approved the renewal." in user_content
    assert "First transcript: the renewal was rejected." not in user_content
    assert "acct-acme" in user_content
    assert "Acme Corporation" in user_content
    assert "Lisa Patel" in user_content
    assert "provider-transcript-selected" in user_content
    assert "Use Acme's corrected legal name." in user_content

    response_schema = provider_request["response_format"]["json_schema"]["schema"]
    assert set(response_schema["properties"]) == {"summary", "risks"}
    assert set(response_schema["required"]) == {"summary", "risks"}
    assert response_schema["additionalProperties"] is False
    assert {key: provider_request[key] for key in generation_config} == generation_config
    if persist:
        assert saved_inputs == [
            {
                "meetingUuid": meeting_uuid,
                "transcriptUuid": selected_transcript_uuid,
                "requestedSections": ["summary", "risks"],
                **_CONFIGURED_OUTPUT,
                "model": _EFFECTIVE_MODEL,
            }
        ]
    else:
        assert saved_inputs == []
    assert _terminal_result(events) == {
        "meeting_uuid": meeting_uuid,
        "transcript_uuid": selected_transcript_uuid,
        "action_items": [],
        **_CONFIGURED_OUTPUT,
        "has_transcript": True,
        "model": _EFFECTIVE_MODEL,
        "persisted": persist,
    }


@pytest.mark.asyncio
async def test_configured_transcript_summary_accepts_model_without_temperature(
    monkeypatch,
    isolated_service_registry,
):
    provider_calls = _register_transcript_summary_provider(
        monkeypatch,
        isolated_service_registry,
        {"summary": "Approved."},
    )
    _record_transcript_graphql(
        monkeypatch,
        _meeting_with_transcripts(
            "meeting-1",
            [
                {
                    "uuid": "transcript-1",
                    "meetingId": "meeting-1",
                    "raw": "The renewal was approved.",
                }
            ],
        ),
    )

    result = _terminal_result(
        await _run_transcript_summary_tool(
            {
                "meeting_uuid": "meeting-1",
                "mode": "configured",
                "transcript_uuid": "transcript-1",
                "requested_sections": ["summary"],
                "llm_config": {"model": "anthropic/claude-sonnet-4-20250514"},
                "persist": False,
            }
        )
    )

    assert result["summary"] == "Approved."
    assert provider_calls[0]["model"] == "anthropic/claude-sonnet-4-20250514"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({}, "transcript_uuid is required"),
        (
            {"transcript_uuid": "transcript-1", "llm_config": {}},
            "llm_config.model is required",
        ),
        ({"transcript_uuid": "transcript-1", "requested_sections": []}, "at least one"),
        ({"transcript_uuid": "transcript-1", "requested_sections": ["summary", "summary"]}, "duplicate"),
        (
            {"transcript_uuid": "transcript-1", "requested_sections": ["review_text"]},
            "requested_sections",
        ),
        (
            {
                "transcript_uuid": "transcript-1",
                "llm_config": {
                    "model": "openai/gpt-5.4-mini",
                    "response_format": {"type": "json_object"},
                },
            },
            "response_format",
        ),
    ],
)
@pytest.mark.asyncio
async def test_configured_transcript_summary_rejects_invalid_public_inputs(
    monkeypatch,
    isolated_service_registry,
    overrides,
    message,
):
    provider_calls = _register_transcript_summary_provider(monkeypatch, isolated_service_registry)
    graphql_operations, _saved_inputs = _record_transcript_graphql(
        monkeypatch,
        _meeting_with_transcripts("meeting-1", []),
    )
    arguments = {
        "meeting_uuid": RealTestDataFactory.create_unique_id("meeting"),
        "mode": "configured",
        "requested_sections": ["summary"],
        "llm_config": {"model": "openai/gpt-5.4-mini"},
        "persist": False,
        **overrides,
    }

    error = _terminal_error(await _run_transcript_summary_tool(arguments))

    assert message in error["error_message"]
    assert graphql_operations == []
    assert provider_calls == []


@pytest.mark.parametrize(
    ("transcript_rows", "expected_message"),
    [
        (
            [{"uuid": "other-transcript", "meetingId": "meeting-1", "raw": "Other transcript"}],
            "was not found",
        ),
        (
            [{"uuid": "selected-transcript", "meetingId": "meeting-2", "raw": "Wrong meeting"}],
            "belongs to meeting meeting-2",
        ),
    ],
)
@pytest.mark.asyncio
async def test_configured_transcript_summary_rejects_invalid_transcript_identity(
    monkeypatch,
    isolated_service_registry,
    transcript_rows,
    expected_message,
):
    provider_calls = _register_transcript_summary_provider(monkeypatch, isolated_service_registry)
    _operations, saved_inputs = _record_transcript_graphql(
        monkeypatch,
        _meeting_with_transcripts("meeting-1", transcript_rows),
    )

    error = _terminal_error(
        await _run_transcript_summary_tool(
            {
                "meeting_uuid": "meeting-1",
                "mode": "configured",
                "transcript_uuid": "selected-transcript",
                "requested_sections": ["summary"],
                "llm_config": {"model": "openai/gpt-5.4-mini"},
                "persist": True,
            }
        )
    )

    assert expected_message in error["error_message"]
    assert saved_inputs == []
    assert provider_calls == []


@pytest.mark.parametrize(
    ("transcripts", "expected_message"),
    [
        ("not-a-list", "malformed transcripts"),
        ([{"uuid": "transcript-1"}, "not-an-object"], "malformed transcript entry"),
    ],
)
@pytest.mark.asyncio
async def test_configured_transcript_summary_rejects_malformed_transcript_payloads(
    monkeypatch,
    isolated_service_registry,
    transcripts,
    expected_message,
):
    provider_calls = _register_transcript_summary_provider(
        monkeypatch,
        isolated_service_registry,
    )
    _record_transcript_graphql(
        monkeypatch,
        {"uuid": "meeting-1", "transcripts": transcripts},
    )

    error = _terminal_error(
        await _run_transcript_summary_tool(
            {
                "meeting_uuid": "meeting-1",
                "mode": "configured",
                "transcript_uuid": "transcript-1",
                "requested_sections": ["summary"],
                "llm_config": {"model": "openai/gpt-5.4-mini"},
                "persist": False,
            }
        )
    )

    assert expected_message in error["error_message"]
    assert provider_calls == []


@pytest.mark.parametrize(
    ("requested_sections", "meeting_context", "provider_content", "expected_message"),
    [
        (
            ["summary"],
            None,
            {"summary": "Approved.", "risks": []},
            "JSON schema",
        ),
        (
            ["action_items"],
            {"linked_accounts": [{"account_id": "acct-1", "account_name": "Acme"}]},
            {
                "action_items": [
                    {
                        "title": "Send plan",
                        "owner": "Sam",
                        "description": "Send the plan.",
                        "due": None,
                        "priority": "high",
                        "linked_account_id": "acct-unknown",
                        "linked_account_name": "Unknown",
                    }
                ]
            },
            "unknown or mismatched linked account",
        ),
    ],
)
@pytest.mark.asyncio
async def test_configured_transcript_summary_rejects_invalid_provider_output(
    monkeypatch,
    isolated_service_registry,
    requested_sections,
    meeting_context,
    provider_content,
    expected_message,
):
    provider_calls = _register_transcript_summary_provider(
        monkeypatch,
        isolated_service_registry,
        provider_content,
    )
    meeting = _meeting_with_transcripts(
        "meeting-1",
        [{"uuid": "transcript-1", "meetingId": "meeting-1", "raw": "Sam discussed the renewal."}],
    )
    _operations, saved_inputs = _record_transcript_graphql(monkeypatch, meeting)

    error = _terminal_error(
        await _run_transcript_summary_tool(
            {
                "meeting_uuid": "meeting-1",
                "mode": "configured",
                "transcript_uuid": "transcript-1",
                "requested_sections": requested_sections,
                "meeting_context": meeting_context,
                "llm_config": {"model": "openai/gpt-5.4-mini"},
                "persist": True,
            }
        )
    )

    assert expected_message in error["error_message"]
    assert saved_inputs == []
    assert len(provider_calls) == 1


@pytest.mark.asyncio
async def test_legacy_transcript_summary_cache_hit_preserves_public_result(
    monkeypatch,
    isolated_service_registry,
):
    provider_calls = _register_transcript_summary_provider(monkeypatch, isolated_service_registry)
    graphql_operations: list[str] = []

    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        graphql_operations.append(operation_name)
        if operation_name == "MeetingTranscriptSummary":
            return {
                "meeting": {
                    "uuid": "meeting-cached",
                    "transcriptSummary": "Cached renewal summary.",
                    "transcriptActionItems": [],
                    "transcriptRisks": [],
                    "transcriptSummaryModel": "openai/gpt-5.4-mini-effective",
                }
            }
        raise AssertionError("Legacy cache hit must not fetch transcript or persist")

    monkeypatch.setattr(transcript_summary, "execute_graphql", fake_execute_graphql)

    result = _terminal_result(await _run_transcript_summary_tool({"meeting_uuid": "meeting-cached"}))

    assert result == {
        "meeting_uuid": "meeting-cached",
        "transcript_uuid": None,
        "summary": "Cached renewal summary.",
        "action_items": [],
        "risks": [],
        "has_transcript": True,
        "model": "openai/gpt-5.4-mini-effective",
        "persisted": True,
    }
    assert graphql_operations == ["MeetingTranscriptSummary"]
    assert provider_calls == []


@pytest.mark.asyncio
async def test_legacy_transcript_summary_returns_unpersisted_result_when_writeback_fails(
    monkeypatch,
    isolated_service_registry,
):
    _provider_calls = _register_transcript_summary_provider(
        monkeypatch,
        isolated_service_registry,
        {
            "summary": "Generated renewal summary.",
            "action_items": [],
            "risks": [],
        },
    )
    meeting = _meeting_with_transcripts(
        "meeting-writeback-failure",
        [
            {
                "uuid": "transcript-writeback-failure",
                "meetingId": "meeting-writeback-failure",
                "raw": "Sam approved the renewal.",
            }
        ],
    )
    _operations, saved_inputs = _record_transcript_graphql(
        monkeypatch,
        meeting,
        save_error=ToolError("Core writeback unavailable", tool_name="get_transcript_summary"),
    )

    result = _terminal_result(
        await _run_transcript_summary_tool(
            {
                "meeting_uuid": "meeting-writeback-failure",
                "force": True,
            }
        )
    )

    assert result["summary"] == "Generated renewal summary."
    assert result["model"] == "openai/gpt-5.4-mini-effective"
    assert result["persisted"] is False
    assert len(saved_inputs) == 1


@pytest.mark.asyncio
async def test_search_meetings_defaults_calendar_wide_scope_to_current_user(monkeypatch):
    """Calendar-wide search without rep_ids must not query the global meeting set."""
    captured: dict = {}
    _set_calendar_user()

    async def fake_execute_graphql(_operation_name, _query, variables, **_kwargs):
        captured["input"] = variables["input"]
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.search_meetings(
        start_date_time="2026-05-20T00:00:00+00:00",
        end_date_time="2026-05-21T00:00:00+00:00",
    )
    assert captured["input"]["attendeeUserIds"] == ["self"]

    await meetings_tools.search_meetings(rep_ids=["self"])
    assert captured["input"]["attendeeUserIds"] == ["self"]

    await meetings_tools.search_meetings(rep_ids=["self"], response_status="accepted")
    assert captured["input"]["acceptedByUserIds"] == ["self"]


@pytest.mark.asyncio
async def test_search_meetings_preserves_self_and_explicit_teammate_filters(monkeypatch):
    captured: dict = {}
    _set_calendar_user()

    async def fake_execute_graphql(_operation_name, _query, variables, **_kwargs):
        captured["input"] = variables["input"]
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.search_meetings(rep_ids=["self", "teammate-user-id"])

    assert captured["input"]["attendeeUserIds"] == ["self", "teammate-user-id"]


@pytest.mark.asyncio
async def test_search_meetings_requires_human_subject_for_self_scope(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run without a human subject")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(meetings_tools, "get_effective_user_subject", lambda: None)

    with pytest.raises(ToolError, match="Current user context"):
        await meetings_tools.search_meetings(rep_ids=["self"])


@pytest.mark.asyncio
async def test_search_meetings_accepts_delegated_human_for_self_scope(monkeypatch):
    captured: dict = {}
    user_id = canonical_test_user_id("auth0|delegated-calendar-user")
    principal = build_internal_proxy_principal(tenant_id="tenant-a", user_id=user_id)
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=user_id,
        auth_principal=principal,
    )

    async def fake_execute_graphql(_operation_name, _query, variables, **_kwargs):
        captured["input"] = variables["input"]
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.search_meetings(rep_ids=["self"])

    assert captured["input"]["attendeeUserIds"] == ["self"]


@pytest.mark.asyncio
async def test_search_meetings_rejects_service_principal_for_self_scope(monkeypatch):
    set_tenant_context("tenant-a")
    set_auth_principal(build_service_principal(tenant_id="tenant-a"))

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run for a service principal")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="Current user context"):
        await meetings_tools.search_meetings(rep_ids=["self"])


@pytest.mark.asyncio
async def test_search_meetings_rejects_duplicate_self_filter(monkeypatch):
    _set_calendar_user()

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run for duplicate rep IDs")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="duplicate id `self`"):
        await meetings_tools.search_meetings(rep_ids=["self", "self"])


@pytest.mark.asyncio
async def test_search_meetings_all_and_account_scopes_skip_self_filter(monkeypatch):
    """rep_ids=['all'] and account-scoped search must not inject the current user filter."""
    captured: dict = {}
    _set_calendar_user()

    async def fake_execute_graphql(_operation_name, _query, variables, **_kwargs):
        captured["input"] = variables["input"]
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.search_meetings(rep_ids=["all"])
    assert "attendeeUserIds" not in captured["input"]

    await meetings_tools.search_meetings(record_id="account-123")
    assert captured["input"]["accountId"] == "account-123"
    assert "attendeeUserIds" not in captured["input"]


@pytest.mark.asyncio
async def test_search_meetings_rejects_padded_name_before_graphql(monkeypatch):
    """Exact-contract: name must not soft-strip surrounding whitespace.

    Deletion test: restore validate_non_empty_string (strip) → GraphQL runs / no raise.
    """

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL must not run for padded name")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="name cannot contain surrounding whitespace"):
        await meetings_tools.search_meetings(name=" Afternoon ")


@pytest.mark.asyncio
async def test_search_meetings_uuid_lookup_fails_when_any_id_missing(monkeypatch):
    """Direct meeting_uuids lookup must not soft-succeed by dropping missing ids.

    Deletion test: restore silent omit → this returns count=1 and the raise fails.
    """

    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        assert operation_name == "MeetingsByUuids"
        return {
            "meetingsByUuids": [
                {
                    "uuid": "meeting-1",
                    "name": "Customer Sync",
                    "startDateTime": "2026-05-20T09:00:00+00:00",
                    "endDateTime": "2026-05-20T09:30:00+00:00",
                    "attendees": [],
                    "customFields": {},
                }
            ]
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="meeting_uuids not found: meeting-missing") as exc_info:
        await meetings_tools.search_meetings(meeting_uuids=["meeting-1", "meeting-missing"])

    assert exc_info.value.error_type == "MEETING_NOT_FOUND"


@pytest.mark.asyncio
async def test_search_meetings_rejects_explicit_empty_uuid_lookup_before_broad_search(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("empty direct lookup must not broaden into calendar search")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="meeting_uuids must include at least one UUID"):
        await meetings_tools.search_meetings(meeting_uuids=[])


@pytest.mark.asyncio
async def test_search_meetings_attendee_filter_tolerates_missing_detail_uuid(monkeypatch):
    """Search→detail must keep searching when a search hit disappears before detail fetch.

    Deletion test: move MEETING_NOT_FOUND into `_fetch_raw_meetings_by_uuid` → this raises.
    """
    _set_calendar_user()

    async def fake_execute_graphql(operation_name, _query, variables, **_kwargs):
        if operation_name == "SearchSynclyMeetings":
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {"uuid": "gone", "name": "Gone"},
                        {"uuid": "kept", "name": "Kept"},
                    ],
                    "pagination": {"total": 2},
                }
            }
        if operation_name == "MeetingsByUuids":
            return {
                "meetingsByUuids": [
                    {
                        "uuid": "kept",
                        "name": "Kept",
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                        "attendees": [
                            {"email": "target@example.com", "name": "Target", "isInternal": False},
                        ],
                    }
                ]
            }
        raise AssertionError(operation_name)

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(attendee_email="target@example.com", limit=5)

    assert result["count"] == 1
    assert result["meetings"][0]["uuid"] == "kept"


@pytest.mark.asyncio
async def test_search_meetings_attendee_filter_pages_until_match(monkeypatch):
    """Attendee filters must page the search index until a match fills the limit."""
    _set_calendar_user()
    monkeypatch.setattr(meetings_tools, "MEETING_SEARCH_PAGE_SIZE", 1)
    offsets: list[int] = []

    async def fake_execute_graphql(operation_name, _query, variables, **_kwargs):
        if operation_name == "SearchSynclyMeetings":
            offset = variables["input"].get("offset", 0)
            offsets.append(offset)
            meeting_id = f"meeting-{offset + 1}"
            return {
                "searchSynclyMeetings": {
                    "data": [{"uuid": meeting_id, "name": meeting_id}],
                    "pagination": {"total": 2},
                }
            }
        if operation_name == "MeetingsByUuids":
            meeting_id = variables["uuids"][0]
            email = "target@example.com" if meeting_id == "meeting-2" else "other@example.com"
            return {
                "meetingsByUuids": [
                    {
                        "uuid": meeting_id,
                        "name": meeting_id,
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                        "attendees": [{"email": email, "name": "A", "isInternal": False}],
                    }
                ]
            }
        raise AssertionError(operation_name)

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(attendee_email="target@example.com", limit=1)

    assert offsets == [0, 1]
    assert result["count"] == 1
    assert result["meetings"][0]["uuid"] == "meeting-2"
    assert result["has_more"] is False


@pytest.mark.asyncio
async def test_search_meetings_attendee_filter_marks_incomplete_scan(monkeypatch):
    """Stopping early must not report a complete total."""
    _set_calendar_user()
    monkeypatch.setattr(meetings_tools, "MEETING_SEARCH_PAGE_SIZE", 1)

    async def fake_execute_graphql(operation_name, _query, variables, **_kwargs):
        if operation_name == "SearchSynclyMeetings":
            return {
                "searchSynclyMeetings": {
                    "data": [{"uuid": "meeting-1", "name": "Meeting 1"}],
                    "pagination": {"total": 2},
                }
            }
        if operation_name == "MeetingsByUuids":
            return {
                "meetingsByUuids": [
                    {
                        "uuid": "meeting-1",
                        "name": "Meeting 1",
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                        "attendees": [
                            {"email": "target@example.com", "name": "Target", "isInternal": False},
                        ],
                    }
                ]
            }
        raise AssertionError(operation_name)

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(attendee_email="target@example.com", limit=1)

    assert result["count"] == 1
    assert result["has_more"] is True
    assert result["total"] is None


@pytest.mark.asyncio
async def test_search_meetings_response_status_filter_uses_target_attendee(monkeypatch):
    """response_status must match the filtered attendee, not another invitee."""
    attendees = [
        {
            "email": "other@example.com",
            "name": "Other",
            "isInternal": False,
            "responseStatus": "accepted",
        },
        {
            "email": "justin@example.com",
            "name": "Justin",
            "isInternal": False,
            "responseStatus": "needsAction",
        },
    ]

    async def fake_execute_graphql(_operation_name, _query, _variables, **_kwargs):
        return {
            "meetingsByUuids": [
                {
                    "uuid": "meeting-1",
                    "name": "Customer Sync",
                    "startDateTime": "2026-05-20T09:00:00+00:00",
                    "endDateTime": "2026-05-20T09:30:00+00:00",
                    "attendees": attendees,
                }
            ]
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    accepted = await meetings_tools.search_meetings(
        meeting_uuids=["meeting-1"],
        attendee_email="justin@example.com",
        response_status="accepted",
    )
    needs_action = await meetings_tools.search_meetings(
        meeting_uuids=["meeting-1"],
        attendee_email="justin@example.com",
        response_status="needsAction",
    )

    assert accepted == {"count": 0, "meetings": []}
    assert needs_action["count"] == 1
    assert any(
        a.get("email") == "justin@example.com" and a.get("responseStatus") == "needsAction"
        for a in needs_action["meetings"][0]["attendees"]
    )


@pytest.mark.asyncio
async def test_search_meetings_keeps_plain_search_rows_lightweight(monkeypatch):
    operations: list[str] = []
    _set_calendar_user()

    async def fake_execute_graphql(operation_name, query, _variables, **_kwargs):
        operations.append(operation_name)
        assert operation_name == "SearchSynclyMeetings"
        assert "customFields" in query
        return {
            "searchSynclyMeetings": {
                "data": [
                    {
                        "uuid": "meeting-1",
                        "name": "Customer Sync",
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                        "accounts": [{"accountId": "acct-1", "accountName": "Acme"}],
                        "customFields": {
                            "meeting_purpose": {
                                "value": "qbr",
                                "label": "QBR",
                                "color": "#2563EB",
                            },
                            "other_field": {"value": "skip me"},
                        },
                    },
                    {
                        "uuid": "meeting-2",
                        "name": "Internal Prep",
                        "startDateTime": "2026-05-20T10:00:00+00:00",
                        "endDateTime": "2026-05-20T10:30:00+00:00",
                        "accounts": [{"accountId": "acct-2", "accountName": "Beta"}],
                    },
                ],
                "pagination": {"total": 2},
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(name="Customer")

    assert operations == ["SearchSynclyMeetings"]
    assert result["count"] == 2
    assert result["total"] == 2
    assert [meeting["uuid"] for meeting in result["meetings"]] == ["meeting-1", "meeting-2"]
    assert result["meetings"][0]["account"] == "Acme"
    assert result["meetings"][1]["account"] == "Beta"
    assert result["meetings"][0]["customFields"] == {
        "meeting_purpose": {
            "value": "qbr",
            "label": "QBR",
            "color": "#2563EB",
        }
    }
    assert "customFields" not in result["meetings"][1]
    assert "attendees" not in result["meetings"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"attendee_email": ""}, "attendee_email is required"),
        ({"record_id": ""}, "record_id is required"),
        ({"record_id": " account-123 "}, "record_id cannot contain surrounding whitespace"),
        ({"rep_ids": [" self "]}, r"rep_ids\[\] cannot contain surrounding whitespace"),
        ({"meeting_uuids": [" meeting-1 "]}, r"meeting_uuids\[\] cannot contain surrounding whitespace"),
    ],
)
async def test_search_meetings_rejects_malformed_filters_before_broadening_scope(kwargs, message):
    with pytest.raises(ToolError, match=message):
        await meetings_tools.search_meetings(**kwargs)


@pytest.mark.asyncio
async def test_search_meetings_exact_lookup_preserves_requested_order_and_detail_fields(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **_kwargs):
        assert operation_name == "MeetingsByUuids"
        assert "customFields" in query
        assert variables["uuids"] == ["meeting-1", "meeting-2"]
        return {
            "meetingsByUuids": [
                {
                    "uuid": "meeting-2",
                    "name": "Internal Prep",
                    "startDateTime": "2026-05-20T10:00:00+00:00",
                    "endDateTime": "2026-05-20T10:30:00+00:00",
                    "customFields": {"meeting_purpose": {"value": "internal", "label": "Internal"}},
                    "attendees": [],
                },
                {
                    "uuid": "meeting-1",
                    "name": "Customer Sync",
                    "startDateTime": "2026-05-20T09:00:00+00:00",
                    "endDateTime": "2026-05-20T09:30:00+00:00",
                    "customFields": {
                        "meeting_purpose": {
                            "value": "customer",
                            "label": "Customer",
                            "color": "#059669",
                        }
                    },
                    "attendees": [
                        {
                            "email": "justin@example.com",
                            "name": "Justin",
                            "isInternal": False,
                            "responseStatus": "accepted",
                        }
                    ],
                },
            ]
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(meeting_uuids=["meeting-1", "meeting-2"])

    assert [meeting["uuid"] for meeting in result["meetings"]] == ["meeting-1", "meeting-2"]
    assert result["meetings"][0]["customFields"]["meeting_purpose"]["color"] == "#059669"
    assert result["meetings"][1]["customFields"]["meeting_purpose"]["value"] == "internal"
    assert result["meetings"][0]["attendees"] == [
        {
            "name": "Justin",
            "email": "justin@example.com",
            "internal": False,
            "responseStatus": "accepted",
        }
    ]


@pytest.mark.asyncio
async def test_check_availability_scopes_busy_blocks_to_current_user(monkeypatch):
    captured: dict = {}
    _set_calendar_user(canonical_test_user_id("auth0|availability-user"))

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.check_availability(
        start_date_time="2026-05-20T09:00:00+00:00",
        end_date_time="2026-05-20T10:00:00+00:00",
        min_duration_minutes=30,
    )

    assert result["total_free_slots"] == 1
    assert captured["operation_name"] == "AvailabilitySearch"
    assert captured["kwargs"]["tool_name"] == "check_availability"
    assert captured["variables"]["input"]["attendeeUserIds"] == ["self"]


@pytest.mark.asyncio
async def test_check_availability_rejects_invalid_ranges_before_graphql(monkeypatch):
    _set_calendar_user(canonical_test_user_id("auth0|availability-user"))

    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid ranges")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="end_date_time must be after start_date_time"):
        await meetings_tools.check_availability(
            start_date_time="2026-05-20T10:00:00+00:00",
            end_date_time="2026-05-20T09:00:00+00:00",
        )


@pytest.mark.asyncio
async def test_check_availability_rejects_unbounded_ranges_before_graphql(monkeypatch):
    _set_calendar_user(canonical_test_user_id("auth0|availability-user"))

    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for unbounded availability ranges")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="Date range cannot exceed 62 days"):
        await meetings_tools.check_availability(
            start_date_time="2026-05-01T09:00:00+00:00",
            end_date_time="2026-08-01T09:00:00+00:00",
        )


@pytest.mark.asyncio
async def test_check_availability_rejects_partial_busy_event_pages(monkeypatch):
    _set_calendar_user(canonical_test_user_id("auth0|availability-user"))

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        return {
            "searchSynclyMeetings": {
                "data": [{"startDateTime": "2026-05-20T09:00:00+00:00", "endDateTime": "2026-05-20T09:30:00+00:00"}],
                "pagination": {"total": 2},
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="too many busy events"):
        await meetings_tools.check_availability(
            start_date_time="2026-05-20T09:00:00+00:00",
            end_date_time="2026-05-20T10:00:00+00:00",
        )


@pytest.mark.asyncio
async def test_create_meeting_passes_attachments_to_graphql_input(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_1",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        attendee_emails=["alex@example.com"],
        send_updates="externalOnly",
        attachments=[
            {"file_id": "file_abc", "name": "Q1 Plan.pdf"},
            {"file_id": "file_def", "name": "Roadmap.docx"},
        ],
    )

    assert captured["operation_name"] == "NewMeeting"
    assert captured["kwargs"]["tool_name"] == "create_meeting"
    input_payload = captured["variables"]["input"]
    assert input_payload["attachments"] == [
        {"fileId": "file_abc", "name": "Q1 Plan.pdf"},
        {"fileId": "file_def", "name": "Roadmap.docx"},
    ]
    assert result["attendeeEmails"] == ["alex@example.com"]
    assert result["sendUpdates"] == "externalOnly"
    assert result["sendUpdatesSource"] == "explicit"


@pytest.mark.asyncio
async def test_create_meeting_raises_when_graphql_returns_no_meeting(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        return {"newMeeting": {"meeting": None}}

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="did not return a meeting"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
        )


@pytest.mark.asyncio
async def test_create_meeting_echoes_server_default_send_updates(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_1",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
    )

    assert result["attendeeEmails"] == []
    assert result["sendUpdates"] == meetings_tools.DEFAULT_CREATE_MEETING_SEND_UPDATES
    assert result["sendUpdatesSource"] == "server_default"


@pytest.mark.asyncio
async def test_create_meeting_rejects_blank_title_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid meeting title")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="name is required"):
        await meetings_tools.create_meeting(
            name=" ",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
        )


@pytest.mark.asyncio
async def test_create_meeting_rejects_duplicate_attendee_emails(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for duplicate attendees")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="duplicate email address"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attendee_emails=["Alex@Example.com", "alex@example.com"],
        )


@pytest.mark.asyncio
async def test_create_meeting_preserves_attendee_email_values(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_2",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        attendee_emails=["Alex@Example.com", "SAM@example.com"],
    )

    assert captured["variables"]["input"]["attendeeEmails"] == ["Alex@Example.com", "SAM@example.com"]


@pytest.mark.asyncio
async def test_create_meeting_rejects_invalid_attendee_email_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid attendees")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="invalid email"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attendee_emails=["not-an-email"],
        )

    with pytest.raises(Exception, match="surrounding whitespace"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attendee_emails=[" alex@example.com "],
        )


@pytest.mark.asyncio
async def test_create_meeting_rejects_malformed_attachments(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for malformed attachments")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="attachments\\[1\\].file_id must be a string"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attachments=[
                {"file_id": "file_ok", "name": "Real.pdf"},
                {"name": "no-file-id.pdf"},
            ],
        )

    with pytest.raises(ToolError, match="attachments\\[0\\] must be an object"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attachments=["not-a-dict"],
        )

    with pytest.raises(ToolError, match="attachments\\[0\\] contains unsupported fields: fileId"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attachments=[{"file_id": "file_ok", "fileId": "file_camelcase"}],
        )

    with pytest.raises(ToolError, match="attachments\\[0\\].name must be a non-empty string"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attachments=[{"file_id": "file_ok", "name": " Real.pdf "}],
        )


@pytest.mark.asyncio
async def test_create_meeting_maps_valid_attachment_models(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_2",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        attachments=[
            {"file_id": "file_ok", "name": "Real.pdf"},
            {"file_id": "file_ok2"},  # name optional
        ],
    )

    input_payload = captured["variables"]["input"]
    assert input_payload["attachments"] == [
        {"fileId": "file_ok", "name": "Real.pdf"},
        {"fileId": "file_ok2", "name": None},
    ]


@pytest.mark.asyncio
async def test_create_meeting_omits_attachments_when_none(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_3",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
    )

    assert "attachments" not in captured["variables"]["input"]


@pytest.mark.asyncio
async def test_create_meeting_omits_attachments_when_empty_list(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_4",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        attachments=[],
    )

    assert "attachments" not in captured["variables"]["input"]


@pytest.mark.asyncio
async def test_update_meeting_resolves_add_remove_attendees_with_validation(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append((operation_name, variables))
        if operation_name == "MeetingDetail":
            return {
                "meeting": {
                    "uuid": "meeting-1",
                    "attendees": [
                        {"email": "Current@Example.com"},
                        {"email": "drop@example.com"},
                    ],
                }
            }
        if operation_name == "UpdateMeeting":
            return {
                "updateMeeting": {
                    "success": True,
                    "meeting": {
                        "uuid": "meeting-1",
                        "name": "Sync",
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                    },
                }
            }
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.update_meeting(
        meeting_uuid="meeting-1",
        add_attendee_emails=["New@Example.com", "current@example.com"],
        remove_attendee_emails=["drop@example.com"],
    )

    update_input = calls[-1][1]["input"]
    assert update_input["meetingUuid"] == "meeting-1"
    assert update_input["attendeeEmails"] == ["Current@Example.com", "New@Example.com"]


@pytest.mark.asyncio
async def test_update_meeting_rejects_invalid_attendee_email_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid attendees")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="invalid email"):
        await meetings_tools.update_meeting(
            meeting_uuid="meeting-1",
            attendee_emails=["not-an-email"],
        )


@pytest.mark.asyncio
async def test_update_meeting_rejects_empty_attendee_replace_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for empty attendee replacement")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="Use add_attendee_emails/remove_attendee_emails"):
        await meetings_tools.update_meeting(
            meeting_uuid="meeting-1",
            attendee_emails=[],
        )


@pytest.mark.asyncio
async def test_manage_recording_bot_rejects_unknown_action():
    with pytest.raises(ToolError, match="action must be 'schedule' or 'remove'"):
        await meetings_tools.manage_recording_bot("meeting-1", "destroy")


@pytest.mark.asyncio
async def test_get_transcript_bounds_large_text_and_reports_metadata(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        return {
            "meeting": {
                "uuid": "meeting-1",
                "transcripts": [
                    {
                        "raw": "x" * (meetings_tools.MAX_TRANSCRIPT_TEXT_CHARS + 10),
                        "participantNames": ["Alex"],
                    }
                ],
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    async def fake_fetch_users():
        return []

    monkeypatch.setattr(meetings_tools, "fetch_users", fake_fetch_users)

    result = await meetings_tools.get_transcript("meeting-1")

    assert len(result["text"]) == meetings_tools.MAX_TRANSCRIPT_TEXT_CHARS
    assert result["text_char_count"] == meetings_tools.MAX_TRANSCRIPT_TEXT_CHARS + 10
    assert result["text_truncated"] is True
    assert result["text_char_limit"] == meetings_tools.MAX_TRANSCRIPT_TEXT_CHARS


@pytest.mark.asyncio
async def test_edit_meeting_purpose_rejects_ambiguous_selector_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for ambiguous purpose selectors")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="not both"):
        await meetings_tools.edit_meeting_purpose(
            meeting_uuid="meeting-1",
            purpose_name="Demo",
            purpose_uuid="purpose-1",
        )


@pytest.mark.asyncio
async def test_edit_meeting_purpose_accepts_null_outbox_and_omits_writeback(monkeypatch):
    async def fake_get_meeting_purpose_field_mapping(*, tool_name):
        return "field-1", [{"value": "purpose-demo", "label": "Demo", "color": "#22c55e"}]

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "UpsertFieldObjectValue"
        assert variables["input"] == {
            "fieldUuid": "field-1",
            "objectType": "meetings",
            "objectUuid": "meeting-1",
            "value": "purpose-demo",
        }
        return {"upsertFieldObjectValue": {"success": True, "outbox": None}}

    monkeypatch.setattr(meetings_tools, "_get_meeting_purpose_field_mapping", fake_get_meeting_purpose_field_mapping)
    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.edit_meeting_purpose(meeting_uuid="meeting-1", purpose_name="Demo")

    assert result == {
        "success": True,
        "meeting": {
            "uuid": "meeting-1",
            "purpose": {
                "uuid": "purpose-demo",
                "name": "Demo",
                "color": "#22c55e",
            },
        },
    }


def test_resolve_meeting_purpose_value_rejects_partial_or_padded_matches():
    options = [
        {"value": "purpose-demo", "label": "Demo", "color": None},
        {"value": "purpose-demo-follow-up", "label": "Demo Follow-up", "color": None},
    ]

    with pytest.raises(ToolError, match="No purpose matching"):
        meetings_tools._resolve_meeting_purpose_value(
            purpose_name="dem",
            purpose_uuid=None,
            options=options,
            tool_name="edit_meeting_purpose",
        )

    with pytest.raises(ToolError, match="surrounding whitespace"):
        meetings_tools._resolve_meeting_purpose_value(
            purpose_name=None,
            purpose_uuid=" purpose-demo ",
            options=options,
            tool_name="edit_meeting_purpose",
        )


@pytest.mark.asyncio
async def test_create_meeting_rejects_naive_datetimes_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for naive datetimes")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="timezone offset or Z"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00",
            end_date_time="2026-05-04T15:30:00Z",
        )

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time=" 2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
        )


@pytest.mark.asyncio
async def test_search_transcripts_bounds_limit_and_days_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid transcript search bounds")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="limit must be between 1 and 50"):
        await meetings_tools.search_transcripts("pricing", limit=0)

    with pytest.raises(Exception, match="days must be between 1 and 365"):
        await meetings_tools.search_transcripts("pricing", days=366)


def _schema_for(tool_func):
    return tool_func.get().input_schema_openai


def _schema_branch(schema: dict, field_name: str, schema_type: str) -> dict:
    field = schema["properties"][field_name]
    if field.get("type") == schema_type:
        return field
    for branch in field.get("anyOf", []):
        if isinstance(branch, dict) and branch.get("type") == schema_type:
            return branch
    raise AssertionError(f"No {schema_type} schema branch found for {field_name}: {field}")


def test_meeting_tool_schemas_advertise_bounds_and_enums():
    search_schema = _schema_for(meetings_tools.search_meetings)
    assert search_schema["properties"]["limit"]["minimum"] == 1
    assert search_schema["properties"]["limit"]["maximum"] == 100
    meeting_uuid_schema = _schema_branch(search_schema, "meeting_uuids", "array")
    assert meeting_uuid_schema["minItems"] == 1
    assert meeting_uuid_schema["maxItems"] == meetings_tools.MAX_MEETING_UUIDS
    attendee_email_schema = _schema_branch(search_schema, "attendee_email", "string")
    assert attendee_email_schema["pattern"] == meetings_tools.EMAIL_PATTERN

    availability_schema = _schema_for(meetings_tools.check_availability)
    assert availability_schema["properties"]["min_duration_minutes"]["minimum"] == 1
    assert availability_schema["properties"]["min_duration_minutes"]["maximum"] == 480

    transcript_schema = _schema_for(meetings_tools.search_transcripts)
    assert transcript_schema["properties"]["limit"]["minimum"] == 1
    assert transcript_schema["properties"]["limit"]["maximum"] == 50
    assert transcript_schema["properties"]["days"]["minimum"] == 1
    assert transcript_schema["properties"]["days"]["maximum"] == 365

    update_schema = _schema_for(meetings_tools.update_meeting)
    assert update_schema["properties"]["scope"]["anyOf"][0]["enum"] == ["INSTANCE", "SERIES"]
    assert update_schema["properties"]["send_updates"]["anyOf"][0]["enum"] == ["all", "externalOnly", "none"]
    attendee_list_schema = _schema_branch(update_schema, "add_attendee_emails", "array")
    assert attendee_list_schema["minItems"] == 1
    assert attendee_list_schema["maxItems"] == meetings_tools.MAX_ATTENDEE_EMAILS
    assert attendee_list_schema["items"]["pattern"] == meetings_tools.EMAIL_PATTERN
    attendee_replace_schema = _schema_branch(update_schema, "attendee_emails", "array")
    assert attendee_replace_schema["minItems"] == 1

    create_schema = _schema_for(meetings_tools.create_meeting)
    create_attendee_schema = _schema_branch(create_schema, "attendee_emails", "array")
    assert create_attendee_schema["minItems"] == 1
    attachments_schema = _schema_branch(create_schema, "attachments", "array")
    assert attachments_schema["maxItems"] == meetings_tools.MAX_MEETING_ATTACHMENTS
    assert attachments_schema["items"]["additionalProperties"] is False
    assert attachments_schema["items"]["required"] == ["file_id"]
    assert attachments_schema["items"]["properties"]["file_id"]["minLength"] == 1
    assert attachments_schema["items"]["properties"]["name"]["anyOf"][0]["minLength"] == 1


def test_create_meeting_remains_main_agent_only_for_approval_flow():
    from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS

    consumers = {
        agent_name for agent_name, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items() if "create_meeting" in tool_names
    }
    assert consumers == {"MainAgent"}
