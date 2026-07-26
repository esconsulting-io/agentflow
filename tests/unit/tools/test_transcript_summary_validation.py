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

    # Import a private copy of the module bound to the fake task_executor, then
    # put the ORIGINAL module object back. Leaving the name popped would make
    # the next importer build a fresh module object while earlier importers
    # (e.g. tests/unit/tools/test_meetings_tools.py and
    # tools/meetings/meetings_tools.py's module-level import) keep the old one —
    # an identity split that silently defeats their monkeypatches and lets the
    # real network path run.
    module_name = "tools.meetings.transcript_summary"
    original_module = sys.modules.pop(module_name, None)
    module = importlib.import_module(module_name)
    yield module
    if original_module is not None:
        sys.modules[module_name] = original_module
    else:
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


def test_schema_risk_items_are_description_and_severity_only(ts):
    risk_schema = ts._TRANSCRIPT_SUMMARY_SCHEMA["json_schema"]["schema"]["properties"]["risks"]["items"]
    assert set(risk_schema["properties"]) == {"description", "severity"}
    assert risk_schema["required"] == ["description", "severity"]


def test_summary_risks_keeps_valid_risk(ts):
    result = ts._summary_risks(
        [{"description": "Acme is evaluating a competitor.", "severity": "high"}],
        "meeting-risk-ok",
    )

    assert result == [
        {
            "description": "Acme is evaluating a competitor.",
            "severity": "high",
        }
    ]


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
                "model": ts.DEFAULT_TRANSCRIPT_SUMMARY_LLM_MODEL,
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
