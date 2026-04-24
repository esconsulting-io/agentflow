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


def test_coerce_array_payload_logs_invalid_json_string(ts, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = ts._coerce_array_payload("{not-json", field_name="action_items", meeting_id="m-1")

    assert result == []
    assert len(warnings) == 1
    assert "failed JSON decode" in warnings[0]
    assert "action_items" in warnings[0]
    assert "m-1" in warnings[0]


def test_coerce_array_payload_logs_non_array_json(ts, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = ts._coerce_array_payload('{"a":1}', field_name="risks", meeting_id="m-2")

    assert result == []
    assert len(warnings) == 1
    assert "decoded JSON was not an array" in warnings[0]
    assert "decoded_type=dict" in warnings[0]


def test_normalize_llm_summary_payload_requires_non_empty_summary(ts):
    payload = {
        "summary": "   ",
        "action_items": [{"description": "Do thing"}],
        "risks": [],
    }

    with pytest.raises(ValueError) as exc_info:
        ts._normalize_llm_summary_payload(payload, "meeting-1")

    message = str(exc_info.value)
    assert "missing non-empty summary" in message
    assert "available_keys" in message
    assert "summary_preview=type=str,len=3" in message


def test_normalize_action_items_requires_title(ts):
    result = ts._normalize_action_items(
        [{"owner": "Sam", "description": "Prepare draft", "due": None}],
        "meeting-no-title",
    )

    assert result == []


def test_normalize_action_items_accepts_name_alias(ts):
    result = ts._normalize_action_items(
        [{"name": "Prepare draft", "owner": "Sam", "description": "Prepare draft for review", "due": None}],
        "meeting-name-alias",
    )

    assert result == [
        {
            "title": "Prepare draft",
            "owner": "Sam",
            "description": "Prepare draft for review",
            "due": None,
            "priority": "medium",
            "linked_account_id": None,
            "linked_account_name": None,
        }
    ]


def test_normalize_action_items_legacy_description_fallback_only_when_enabled(ts):
    legacy_item = [{"owner": "Sam", "description": "Prepare draft for review", "due": None}]

    default_result = ts._normalize_action_items(legacy_item, "meeting-legacy-default")
    fallback_result = ts._normalize_action_items(
        legacy_item,
        "meeting-legacy-fallback",
        allow_legacy_description_title_fallback=True,
    )

    assert default_result == []
    assert fallback_result == [
        {
            "title": "Prepare draft for review",
            "owner": "Sam",
            "description": "Prepare draft for review",
            "due": None,
            "priority": "medium",
            "linked_account_id": None,
            "linked_account_name": None,
        }
    ]


def test_normalize_risks_coerces_invalid_severity_without_drop(ts, monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(ts.logger, "warning", lambda message: warnings.append(message))

    result = ts._normalize_risks(
        [{"description": "Potential blocker", "severity": "urgent"}],
        "meeting-3",
    )

    assert result == [{"description": "Potential blocker", "severity": None}]
    assert any("severity_normalized_to_null=1" in warning for warning in warnings)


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

    content, allowed_account_ids = ts._build_summary_prompt_content("Speaker: Update was shipped.")

    assert content.startswith("Reference date context (UTC):")
    assert "\n\nTranscript:\nSpeaker: Update was shipped." in content
    assert allowed_account_ids == set()


def test_build_summary_prompt_content_includes_linked_account_context(ts, monkeypatch):
    monkeypatch.setattr(
        ts,
        "_build_due_date_context",
        lambda *_args, **_kwargs: "Reference date context (UTC)",
    )
    linked_accounts_context = {
        "accounts": [
            {
                "account_id": "acc-nvidia",
                "account_name": "Nvidia",
                "contacts": [
                    {"contact_id": "con-jw", "full_name": "James White", "email": "james@nvidia.com"},
                ],
            }
        ]
    }

    content, allowed_account_ids = ts._build_summary_prompt_content(
        "Speaker: Email James White about revenue.",
        linked_accounts_context=linked_accounts_context,
    )

    assert "Linked account context for optional task linking" in content
    assert '"account_id": "acc-nvidia"' in content
    assert '"full_name": "James White"' in content
    assert allowed_account_ids == {"acc-nvidia"}


def test_build_summary_prompt_content_truncates_linked_account_context(ts, monkeypatch):
    monkeypatch.setattr(ts, "LINKED_ACCOUNTS_CONTEXT_CAP", 140)
    linked_accounts_context = {
        "accounts": [
            {
                "account_id": "acc-one",
                "account_name": "Account One",
                "contacts": [{"contact_id": "c1", "full_name": "Contact One", "email": "one@example.com"}],
            },
            {
                "account_id": "acc-two",
                "account_name": "Account Two",
                "contacts": [{"contact_id": "c2", "full_name": "Contact Two", "email": "two@example.com"}],
            },
        ]
    }

    content, allowed_account_ids = ts._build_summary_prompt_content(
        "Speaker: Follow up with Contact Two.",
        linked_accounts_context=linked_accounts_context,
    )

    assert "truncated to fit prompt budget" in content
    assert allowed_account_ids == {"acc-one", "acc-two"}


def test_normalize_action_items_keeps_only_allowed_linked_accounts(ts):
    result = ts._normalize_action_items(
        [
            {
                "title": "Email contact",
                "owner": "Alec",
                "description": "Email James White about revenue",
                "due": None,
                "priority": "high",
                "linked_account_id": "acc-allowed",
                "linked_account_name": "Nvidia",
            },
            {
                "title": "Schedule follow-up",
                "owner": "Alec",
                "description": "Schedule follow-up call",
                "due": None,
                "priority": "medium",
                "linked_account_id": "acc-hallucinated",
            },
        ],
        "meeting-link-filter",
        allowed_linked_account_ids={"acc-allowed"},
    )

    assert result[0]["linked_account_id"] == "acc-allowed"
    assert result[0]["linked_account_name"] == "Nvidia"
    assert result[1]["linked_account_id"] is None
    assert result[1]["linked_account_name"] is None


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
async def test_summarize_transcript_cached_summary_normalizes_invalid_action_items(ts, monkeypatch):
    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        if operation_name == "MeetingWithTranscript":
            return {
                "meeting": {
                    "uuid": "meeting-cached",
                    "transcriptSummary": "Cached summary",
                    "transcriptActionItems": "not-json",
                    "transcriptRisks": [],
                    "transcripts": [{"raw": "speaker: hello world"}],
                }
            }
        raise AssertionError("Only MeetingWithTranscript should be queried for cached summary path")

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)

    result = await ts.summarize_transcript("meeting-cached", force=False)

    assert result["meeting_id"] == "meeting-cached"
    assert result["summary"] == "Cached summary"
    assert result["has_transcript"] is True
    assert result["action_items"] == []


@pytest.mark.asyncio
async def test_summarize_transcript_cached_summary_keeps_legacy_items_without_title(ts, monkeypatch):
    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        if operation_name == "MeetingWithTranscript":
            return {
                "meeting": {
                    "uuid": "meeting-cached-legacy",
                    "transcriptSummary": "Cached summary",
                    "transcriptActionItems": [{"owner": "Sam", "description": "Prepare draft for review", "due": None}],
                    "transcriptRisks": [],
                    "transcripts": [{"raw": "speaker: hello world"}],
                }
            }
        raise AssertionError("Only MeetingWithTranscript should be queried for cached summary path")

    monkeypatch.setattr(ts, "execute_graphql", fake_execute_graphql)

    result = await ts.summarize_transcript("meeting-cached-legacy", force=False)

    assert result["meeting_id"] == "meeting-cached-legacy"
    assert result["summary"] == "Cached summary"
    assert result["has_transcript"] is True
    assert result["action_items"] == [
        {
            "title": "Prepare draft for review",
            "owner": "Sam",
            "description": "Prepare draft for review",
            "due": None,
            "priority": "medium",
            "linked_account_id": None,
            "linked_account_name": None,
        }
    ]
