from datetime import datetime, timezone
import importlib
import sys
import types

import pytest


@pytest.fixture
def ts(monkeypatch):
    class _DummyOperationConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class _DummyOperationItem:
        def __init__(self, id, payload):
            self.id = id
            self.payload = payload

    async def _dummy_execute_operation(*_args, **_kwargs):
        return []

    fake_task_executor = types.SimpleNamespace(
        OperationConfig=_DummyOperationConfig,
        OperationItem=_DummyOperationItem,
        execute_operation=_dummy_execute_operation,
    )
    monkeypatch.setitem(sys.modules, "framework.llm.task_executor", fake_task_executor)

    module_name = "tools.meetings.transcript_summary"
    sys.modules.pop(module_name, None)
    module = importlib.import_module(module_name)
    yield module
    sys.modules.pop(module_name, None)


def test_value_preview_redacts_string_content(ts):
    preview = ts._value_preview("customer secret payload")
    assert preview == "type=str,len=23"
    assert "customer" not in preview


def test_summary_list_payload_logs_string_mismatch(ts, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = ts._summary_list_payload("{not-json", field_name="action_items", meeting_id="m-1")

    assert result == []
    assert len(warnings) == 1
    assert "type mismatch" in warnings[0]
    assert "actual=str" in warnings[0]
    assert "action_items" in warnings[0]
    assert "m-1" in warnings[0]


def test_summary_list_payload_logs_non_array_mismatch(ts, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = ts._summary_list_payload({"a": 1}, field_name="risks", meeting_id="m-2")

    assert result == []
    assert len(warnings) == 1
    assert "type mismatch" in warnings[0]
    assert "actual=dict" in warnings[0]


def test_validate_llm_summary_payload_requires_non_empty_summary(ts):
    payload = {
        "summary": "   ",
        "action_items": [{"description": "Do thing"}],
        "risks": [],
    }

    with pytest.raises(ValueError) as exc_info:
        ts._validate_llm_summary_payload(payload, "meeting-1")

    message = str(exc_info.value)
    assert "missing non-empty summary" in message
    assert "available_keys" in message
    assert "summary_preview=type=str,len=3" in message


def test_summary_action_items_requires_title(ts):
    result = ts._summary_action_items(
        [{"owner": "Sam", "description": "Prepare draft", "due": None}],
        "meeting-no-title",
    )

    assert result == []


def test_summary_action_items_requires_title_field(ts):
    result = ts._summary_action_items(
        [{"name": "Prepare draft", "owner": "Sam", "description": "Prepare draft for review", "due": None}],
        "meeting-title-required",
    )

    assert result == []


def test_summary_action_items_keeps_valid_linked_account(ts):
    result = ts._summary_action_items(
        [
            {
                "title": "Send renewal plan",
                "owner": "Sam",
                "description": "Send the renewal plan to Acme.",
                "due": "2026-04-20",
                "priority": "high",
                "linked_account_id": "acct-1",
            }
        ],
        "meeting-linked-account",
        linked_accounts_context={"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]},
    )

    assert result == [
        {
            "title": "Send renewal plan",
            "owner": "Sam",
            "description": "Send the renewal plan to Acme.",
            "due": "2026-04-20",
            "priority": "high",
            "linked_account_id": "acct-1",
            "linked_account_name": "Acme",
        }
    ]


def test_summary_action_items_overrides_valid_linked_account_name_from_context(ts):
    result = ts._summary_action_items(
        [
            {
                "title": "Send renewal plan",
                "owner": "Sam",
                "description": "Send the renewal plan to Acme.",
                "due": None,
                "priority": "high",
                "linked_account_id": "acct-1",
                "linked_account_name": "Stale name",
            }
        ],
        "meeting-linked-account-stale-name",
        linked_accounts_context={"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]},
    )

    assert result == [
        {
            "title": "Send renewal plan",
            "owner": "Sam",
            "description": "Send the renewal plan to Acme.",
            "due": None,
            "priority": "high",
            "linked_account_id": "acct-1",
            "linked_account_name": "Acme",
        }
    ]


def test_summary_action_items_drops_unknown_linked_account(ts):
    result = ts._summary_action_items(
        [
            {
                "title": "Send renewal plan",
                "owner": "Sam",
                "description": "Send the renewal plan to Acme.",
                "due": None,
                "priority": "medium",
                "linked_account_id": "acct-unknown",
                "linked_account_name": "Unknown",
            }
        ],
        "meeting-linked-account",
        linked_accounts_context={"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]},
    )

    assert result == [
        {
            "title": "Send renewal plan",
            "owner": "Sam",
            "description": "Send the renewal plan to Acme.",
            "due": None,
            "priority": "medium",
            "linked_account_id": None,
            "linked_account_name": None,
        }
    ]


def test_summary_action_items_drops_linked_account_without_authoritative_name(ts):
    result = ts._summary_action_items(
        [
            {
                "title": "Send renewal plan",
                "owner": "Sam",
                "description": "Send the renewal plan to Acme.",
                "due": None,
                "priority": "medium",
                "linked_account_id": "acct-1",
                "linked_account_name": "Model supplied name",
            }
        ],
        "meeting-linked-account-missing-name",
        linked_accounts_context={"accounts": [{"accountId": "acct-1"}]},
    )

    assert result == [
        {
            "title": "Send renewal plan",
            "owner": "Sam",
            "description": "Send the renewal plan to Acme.",
            "due": None,
            "priority": "medium",
            "linked_account_id": None,
            "linked_account_name": None,
        }
    ]


def test_summary_action_items_drops_ungrounded_linked_account_without_context(ts):
    result = ts._summary_action_items(
        [
            {
                "title": "Send renewal plan",
                "owner": "Sam",
                "description": "Send the renewal plan to Acme.",
                "due": None,
                "priority": "medium",
                "linked_account_id": "acct-hallucinated",
                "linked_account_name": "Acme",
            }
        ],
        "meeting-no-linked-account-context",
    )

    assert result == [
        {
            "title": "Send renewal plan",
            "owner": "Sam",
            "description": "Send the renewal plan to Acme.",
            "due": None,
            "priority": "medium",
            "linked_account_id": None,
            "linked_account_name": None,
        }
    ]


def test_summary_action_items_can_preserve_existing_linked_account_fields(ts):
    result = ts._summary_action_items(
        [
            {
                "title": "Send renewal plan",
                "owner": "Sam",
                "description": "Send the renewal plan to Acme.",
                "due": None,
                "priority": "medium",
                "linked_account_id": "acct-1",
                "linked_account_name": "Acme",
            }
        ],
        "meeting-cached-linked-account",
        preserve_existing_linked_account_fields=True,
    )

    assert result == [
        {
            "title": "Send renewal plan",
            "owner": "Sam",
            "description": "Send the renewal plan to Acme.",
            "due": None,
            "priority": "medium",
            "linked_account_id": "acct-1",
            "linked_account_name": "Acme",
        }
    ]


def test_summary_action_items_drops_description_only_items(ts):
    description_only_item = [{"owner": "Sam", "description": "Prepare draft for review", "due": None}]

    assert ts._summary_action_items(description_only_item, "meeting-description-only") == []


def test_summary_risks_drops_invalid_severity(ts, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = ts._summary_risks(
        [{"description": "Potential blocker", "severity": "urgent"}],
        "meeting-3",
    )

    assert result == []
    assert any("dropped_invalid_severity=1" in warning for warning in warnings)


def test_schema_requires_risk_category(ts):
    risk_schema = ts._TRANSCRIPT_SUMMARY_SCHEMA["json_schema"]["schema"]["properties"]["risks"]["items"]
    assert risk_schema["properties"]["category"]["enum"] == ["churn", "blocker", "timeline", "budget"]
    assert "category" in risk_schema["required"]


def test_summary_risks_accepts_valid_category(ts):
    result = ts._summary_risks(
        [{"description": "Acme is evaluating a competitor.", "severity": "high", "category": "churn"}],
        "meeting-risk-ok",
    )

    assert result == [
        {
            "description": "Acme is evaluating a competitor.",
            "severity": "high",
            "category": "churn",
        }
    ]


def test_summary_risks_keeps_missing_category_as_null(ts):
    """Persisted risks (cached read path) carry no category; keep them with category=None."""
    result = ts._summary_risks(
        [{"description": "Deadline slipping", "severity": "medium"}],
        "meeting-risk-no-category",
    )

    assert result == [
        {
            "description": "Deadline slipping",
            "severity": "medium",
            "category": None,
        }
    ]


def test_summary_risks_drops_invalid_category(ts, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = ts._summary_risks(
        [{"description": "Deadline slipping", "severity": "medium", "category": "scope"}],
        "meeting-risk-bad-category",
    )

    assert result == []
    assert any("dropped_invalid_category=1" in warning for warning in warnings)


def test_build_summary_prompt_content_includes_risk_category_few_shot(ts):
    content = ts._build_summary_prompt_content("Speaker: Update was shipped.")

    assert "Example transcript:" in content
    assert "Example JSON output:" in content
    assert '"category":"churn"' in content


def test_summary_action_items_drops_invalid_priority(ts, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = ts._summary_action_items(
        [
            {
                "title": "Send plan",
                "owner": "Sam",
                "description": "Send the plan.",
                "due": None,
                "priority": "urgent",
            }
        ],
        "meeting-invalid-priority",
    )

    assert result == []
    assert any("dropped_invalid_priority=1" in warning for warning in warnings)


def test_build_due_date_context_includes_reference_date_contract(ts):
    fixed_now = datetime(2026, 4, 10, 16, 45, 30, tzinfo=timezone.utc)

    context = ts._build_due_date_context(fixed_now)

    assert "current_datetime: 2026-04-10T16:45:30Z" in context
    assert "current_date: 2026-04-10 (Friday)" in context
    assert "action_items[].due" in context
    assert "YYYY-MM-DD" in context


def test_build_summary_prompt_content_prefixes_context(ts, monkeypatch):
    monkeypatch.setattr(
        ts,
        "_build_due_date_context",
        lambda *_args, **_kwargs: "Reference date context (UTC):\n- current_date: 2026-04-10 (Friday)",
    )

    content = ts._build_summary_prompt_content("Speaker: Update was shipped.")

    assert content.startswith("Reference date context (UTC):")
    assert "\n\nTranscript:\nSpeaker: Update was shipped." in content


def test_build_summary_prompt_content_includes_linked_accounts(ts, monkeypatch):
    monkeypatch.setattr(ts, "_build_due_date_context", lambda *_args, **_kwargs: "date context")

    content = ts._build_summary_prompt_content(
        "Speaker: Send Acme the renewal plan.",
        linked_accounts_context={"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]},
    )

    assert "Linked account context:" in content
    assert '"accountId":"acct-1"' in content
    assert "action_items[].linked_account_id" in content


def test_build_linked_accounts_context_prompt_applies_size_guard(ts):
    context = {
        "accounts": [
            {
                "accountId": f"acct-{index}",
                "accountName": "A" * 500,
                "contacts": [
                    {
                        "contactId": f"contact-{index}-{contact_index}",
                        "fullName": "B" * 500,
                        "email": ("c" * 500) + "@example.com",
                        "title": "D" * 500,
                    }
                    for contact_index in range(20)
                ],
            }
            for index in range(20)
        ]
    }

    content = ts._build_linked_accounts_context_prompt(context)

    payload = content.splitlines()[1]
    assert len(payload) <= ts.LINKED_ACCOUNTS_CONTEXT_PROMPT_CAP
    assert "A" * (ts.LINKED_ACCOUNT_NAME_MAX_CHARS + 1) not in payload


def test_build_linked_accounts_context_prompt_returns_empty_when_cap_is_too_small(ts, monkeypatch):
    monkeypatch.setattr(ts, "LINKED_ACCOUNTS_CONTEXT_PROMPT_CAP", 5)

    content = ts._build_linked_accounts_context_prompt({"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]})

    assert content == ""


@pytest.mark.asyncio
async def test_summarize_transcript_raises_validation_error_for_non_object_json(ts, monkeypatch):
    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        if operation_name == "MeetingWithTranscript":
            return {
                "meeting": {
                    "uuid": "meeting-invalid-json-shape",
                    "transcriptSummary": None,
                    "transcripts": [{"raw": "speaker: hello world"}],
                }
            }
        raise AssertionError("SaveTranscriptSummary should not be called on validation failure")

    async def fake_execute_operation(_config, tenant_id=None):  # noqa: ARG001
        return [
            {
                "id": "meeting-invalid-json-shape",
                "success": True,
                "result": "[]",
            }
        ]

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ts, "execute_operation", fake_execute_operation)

    with pytest.raises(ts.TranscriptSummaryValidationError, match="not an object"):
        await ts.summarize_transcript("meeting-invalid-json-shape", force=True)


@pytest.mark.asyncio
async def test_summarize_transcript_raises_execution_error_before_validation(ts, monkeypatch):
    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        if operation_name == "MeetingWithTranscript":
            return {
                "meeting": {
                    "uuid": "meeting-exec-error",
                    "transcriptSummary": None,
                    "transcripts": [{"raw": "speaker: hello world"}],
                }
            }
        raise AssertionError("SaveTranscriptSummary should not be called on execution failure")

    async def fake_execute_operation(_config, tenant_id=None):  # noqa: ARG001
        return [
            {
                "id": "meeting-exec-error",
                "success": False,
                "result": None,
                "error": "provider_auth_failure",
            }
        ]

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ts, "execute_operation", fake_execute_operation)

    with pytest.raises(ts.TranscriptSummaryExecutionError, match="provider_auth_failure"):
        await ts.summarize_transcript("meeting-exec-error", force=True)


@pytest.mark.asyncio
async def test_summarize_transcript_cached_summary_drops_invalid_action_items(ts, monkeypatch):
    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        if operation_name == "MeetingTranscriptSummary":
            return {
                "meeting": {
                    "uuid": "meeting-cached",
                    "transcriptSummary": "Cached summary",
                    "transcriptActionItems": "not-json",
                    "transcriptRisks": "not-json",
                }
            }
        raise AssertionError("Only MeetingTranscriptSummary should be queried for cached summary path")

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)

    result = await ts.summarize_transcript("meeting-cached", force=False)

    assert result["meeting_id"] == "meeting-cached"
    assert result["summary"] == "Cached summary"
    assert result["has_transcript"] is True
    assert result["action_items"] == []
    assert result["risks"] == []


@pytest.mark.asyncio
async def test_summarize_transcript_fetches_transcript_only_after_cache_miss(ts, monkeypatch):
    operations: list[str] = []
    saved_inputs: list[dict] = []

    async def fake_execute_graphql(operation_name, _query, variables, **_kwargs):
        operations.append(operation_name)
        if operation_name == "MeetingTranscriptSummary":
            return {
                "meeting": {
                    "uuid": "meeting-cache-miss",
                    "transcriptSummary": None,
                    "transcriptActionItems": None,
                    "transcriptRisks": None,
                }
            }
        if operation_name == "MeetingWithTranscript":
            return {
                "meeting": {
                    "uuid": "meeting-cache-miss",
                    "transcriptSummary": None,
                    "transcriptActionItems": None,
                    "transcriptRisks": None,
                    "transcripts": [{"raw": "Sam: Send the plan."}],
                }
            }
        if operation_name == "SaveTranscriptSummary":
            saved_inputs.append(variables["input"])
            return {"saveTranscriptSummary": {"success": True, "meetingUuid": variables["input"]["meetingUuid"]}}
        raise AssertionError(f"Unexpected GraphQL operation: {operation_name}")

    async def fake_execute_operation(_config, tenant_id=None):  # noqa: ARG001
        return [
            {
                "id": "meeting-cache-miss",
                "result": {
                    "summary": "The plan was discussed.",
                    "action_items": [
                        {
                            "title": "Send plan",
                            "owner": "Sam",
                            "description": "Send the plan.",
                            "due": None,
                            "priority": "medium",
                            "linked_account_id": None,
                            "linked_account_name": None,
                        }
                    ],
                    "risks": [],
                },
            }
        ]

    async def fake_fetch_users():
        return []

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ts, "execute_operation", fake_execute_operation)
    monkeypatch.setattr(ts, "fetch_users", fake_fetch_users)

    result = await ts.summarize_transcript("meeting-cache-miss", force=False)

    assert operations == ["MeetingTranscriptSummary", "MeetingWithTranscript", "SaveTranscriptSummary"]
    assert result["summary"] == "The plan was discussed."
    assert saved_inputs[0]["meetingUuid"] == "meeting-cache-miss"


@pytest.mark.asyncio
async def test_summarize_transcript_logs_unsuccessful_writeback(ts, monkeypatch):
    warnings: list[str] = []

    async def fake_execute_graphql(operation_name, _query, variables, **_kwargs):
        if operation_name == "MeetingWithTranscript":
            return {
                "meeting": {
                    "uuid": "meeting-writeback-false",
                    "transcriptSummary": None,
                    "transcriptActionItems": None,
                    "transcriptRisks": None,
                    "transcripts": [{"raw": "Sam: Send the plan."}],
                }
            }
        if operation_name == "SaveTranscriptSummary":
            return {"saveTranscriptSummary": {"success": False, "meetingUuid": variables["input"]["meetingUuid"]}}
        raise AssertionError(f"Unexpected GraphQL operation: {operation_name}")

    async def fake_execute_operation(_config, tenant_id=None):  # noqa: ARG001
        return [
            {
                "id": "meeting-writeback-false",
                "result": {
                    "summary": "The plan was discussed.",
                    "action_items": [],
                    "risks": [],
                },
            }
        ]

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ts, "execute_operation", fake_execute_operation)
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = await ts.summarize_transcript("meeting-writeback-false", force=True)

    assert result["summary"] == "The plan was discussed."
    assert result["persisted"] is False
    assert any("writeback reported unsuccessful" in message for message in warnings)


@pytest.mark.asyncio
async def test_summarize_transcript_cached_summary_drops_items_without_title(ts, monkeypatch):
    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        if operation_name == "MeetingTranscriptSummary":
            return {
                "meeting": {
                    "uuid": "meeting-cached-missing-title",
                    "transcriptSummary": "Cached summary",
                    "transcriptActionItems": [{"owner": "Sam", "description": "Prepare draft for review", "due": None}],
                    "transcriptRisks": [],
                }
            }
        raise AssertionError("Only MeetingTranscriptSummary should be queried for cached summary path")

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)

    result = await ts.summarize_transcript("meeting-cached-missing-title", force=False)

    assert result["meeting_id"] == "meeting-cached-missing-title"
    assert result["summary"] == "Cached summary"
    assert result["has_transcript"] is True
    assert result["action_items"] == []


@pytest.mark.asyncio
async def test_summarize_transcript_cached_summary_preserves_linked_account_fields(ts, monkeypatch):
    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        if operation_name == "MeetingTranscriptSummary":
            return {
                "meeting": {
                    "uuid": "meeting-cached-linked-account",
                    "transcriptSummary": "Cached summary",
                    "transcriptActionItems": [
                        {
                            "title": "Send renewal plan",
                            "owner": "Sam",
                            "description": "Send the renewal plan to Acme.",
                            "due": None,
                            "priority": "medium",
                            "linked_account_id": "acct-1",
                            "linked_account_name": "Acme",
                        }
                    ],
                    "transcriptRisks": [],
                }
            }
        raise AssertionError("Only MeetingTranscriptSummary should be queried for cached summary path")

    async def fake_fetch_users():
        return []

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ts, "fetch_users", fake_fetch_users)

    result = await ts.summarize_transcript("meeting-cached-linked-account", force=False)

    assert result["action_items"] == [
        {
            "title": "Send renewal plan",
            "owner": "Sam",
            "description": "Send the renewal plan to Acme.",
            "due": None,
            "priority": "medium",
            "linked_account_id": "acct-1",
            "linked_account_name": "Acme",
        }
    ]


@pytest.mark.asyncio
async def test_summarize_transcript_cached_summary_preserves_linked_account_fields_with_unrelated_context(
    ts,
    monkeypatch,
):
    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        if operation_name == "MeetingTranscriptSummary":
            return {
                "meeting": {
                    "uuid": "meeting-cached-linked-account",
                    "transcriptSummary": "Cached summary",
                    "transcriptActionItems": [
                        {
                            "title": "Send renewal plan",
                            "owner": "Sam",
                            "description": "Send the renewal plan to Acme.",
                            "due": None,
                            "priority": "medium",
                            "linked_account_id": "acct-1",
                            "linked_account_name": "Acme",
                        }
                    ],
                    "transcriptRisks": [],
                }
            }
        raise AssertionError("Only MeetingTranscriptSummary should be queried for cached summary path")

    async def fake_fetch_users():
        return []

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ts, "fetch_users", fake_fetch_users)

    result = await ts.summarize_transcript(
        "meeting-cached-linked-account",
        force=False,
        linked_accounts_context={"accounts": [{"accountId": "acct-2", "accountName": "Beta"}]},
    )

    assert result["action_items"] == [
        {
            "title": "Send renewal plan",
            "owner": "Sam",
            "description": "Send the renewal plan to Acme.",
            "due": None,
            "priority": "medium",
            "linked_account_id": "acct-1",
            "linked_account_name": "Acme",
        }
    ]


@pytest.mark.asyncio
async def test_summarize_transcript_persists_linked_accounts_in_agentflow_writeback(ts, monkeypatch):
    saved_inputs: list[dict] = []

    async def fake_execute_graphql(operation_name, _query, variables, **_kwargs):
        if operation_name == "MeetingWithTranscript":
            return {
                "meeting": {
                    "uuid": "meeting-generated-linked-account",
                    "transcriptSummary": None,
                    "transcriptActionItems": None,
                    "transcriptRisks": None,
                    "transcripts": [{"raw": "Sam: Send Acme the renewal plan."}],
                }
            }
        if operation_name == "SaveTranscriptSummary":
            saved_inputs.append(variables["input"])
            return {"saveTranscriptSummary": {"success": True, "meetingUuid": variables["input"]["meetingUuid"]}}
        raise AssertionError(f"Unexpected GraphQL operation: {operation_name}")

    async def fake_execute_operation(_config, tenant_id=None):  # noqa: ARG001
        return [
            {
                "id": "meeting-generated-linked-account",
                "result": {
                    "summary": "Acme renewal planning was discussed.",
                    "action_items": [
                        {
                            "title": "Send renewal plan",
                            "owner": "Sam",
                            "description": "Send the renewal plan to Acme.",
                            "due": None,
                            "priority": "high",
                            "linked_account_id": "acct-1",
                            "linked_account_name": "Acme",
                        }
                    ],
                    "risks": [],
                },
            }
        ]

    async def fake_fetch_users():
        return []

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(ts, "execute_operation", fake_execute_operation)
    monkeypatch.setattr(ts, "fetch_users", fake_fetch_users)

    result = await ts.summarize_transcript(
        "meeting-generated-linked-account",
        force=True,
        linked_accounts_context={"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]},
    )

    assert result["action_items"][0]["linked_account_id"] == "acct-1"
    assert result["persisted"] is True
    assert saved_inputs == [
        {
            "meetingUuid": "meeting-generated-linked-account",
            "summary": "Acme renewal planning was discussed.",
            "actionItems": [
                {
                    "title": "Send renewal plan",
                    "owner": "Sam",
                    "description": "Send the renewal plan to Acme.",
                    "due": None,
                    "priority": "high",
                    "linked_account_id": "acct-1",
                    "linked_account_name": "Acme",
                }
            ],
            "risks": [],
            "model": ts.DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
        }
    ]
