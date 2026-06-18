"""Unit coverage for the agent-owned meeting-review path.

Covers the categorized-risk validation added to the shared transcript-summary
module and the ``review_meeting`` MeetingsAgent tool, which reuses the proven
``saveTranscriptSummary`` upsert via ``summarize_transcript``. Network is stubbed
at the ``ts``/``meetings_tools`` module boundary, following the established
pattern in ``test_transcript_summary_validation.py``.
"""

import importlib
import sys
import types

import pytest

from framework.exceptions import ToolError
from framework.registry import tool_registry
from tools.meetings import meetings_tools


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


# ---------- Schema + risk-category validation ----------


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


def test_build_summary_prompt_content_includes_few_shot(ts):
    content = ts._build_summary_prompt_content("Speaker: Update was shipped.")

    assert "Example transcript:" in content
    assert "Example JSON output:" in content
    assert '"category":"churn"' in content


# ---------- review_meeting tool ----------


def _patch_summarize(monkeypatch, fake):
    """Replace summarize_transcript at its import site for meetings_tools."""
    fake_module = types.ModuleType("tools.meetings.transcript_summary")

    class NoTranscriptError(RuntimeError):
        pass

    class TranscriptNotFoundError(RuntimeError):
        pass

    class TranscriptPendingError(RuntimeError):
        pass

    class TranscriptSummaryExecutionError(RuntimeError):
        pass

    class TranscriptSummaryValidationError(RuntimeError):
        pass

    fake_module.NoTranscriptError = NoTranscriptError
    fake_module.TranscriptNotFoundError = TranscriptNotFoundError
    fake_module.TranscriptPendingError = TranscriptPendingError
    fake_module.TranscriptSummaryExecutionError = TranscriptSummaryExecutionError
    fake_module.TranscriptSummaryValidationError = TranscriptSummaryValidationError
    fake_module.summarize_transcript = fake
    monkeypatch.setitem(sys.modules, "tools.meetings.transcript_summary", fake_module)
    return fake_module


@pytest.mark.asyncio
async def test_review_meeting_returns_persisted_review(monkeypatch):
    captured: dict = {}

    async def fake_summarize(meeting_id, *, force):
        captured["meeting_id"] = meeting_id
        captured["force"] = force
        return {
            "meeting_id": meeting_id,
            "summary": "Annual plan decided; Sam to send renewal plan.",
            "action_items": [
                {
                    "title": "Send Acme renewal plan",
                    "owner": "Sam",
                    "description": "Send the annual renewal plan to Acme.",
                    "due": "2026-04-24",
                    "priority": "high",
                    "linked_account_id": None,
                    "linked_account_name": None,
                    "userId": "u-1",
                    "email": "sam@example.com",
                }
            ],
            "risks": [{"description": "Acme evaluating a competitor.", "severity": "high", "category": "churn"}],
            "has_transcript": True,
            "persisted": True,
        }

    _patch_summarize(monkeypatch, fake_summarize)

    result = await meetings_tools.review_meeting("meeting-1")

    assert captured == {"meeting_id": "meeting-1", "force": True}
    assert result["persisted"] is True
    assert result["summary"].startswith("Annual plan decided")
    assert result["action_items"][0]["userId"] == "u-1"
    assert result["risks"][0]["category"] == "churn"
    assert result["has_transcript"] is True


@pytest.mark.asyncio
async def test_review_meeting_honors_force_false(monkeypatch):
    captured: dict = {}

    async def fake_summarize(meeting_id, *, force):
        captured["force"] = force
        return {
            "meeting_id": meeting_id,
            "summary": "Cached.",
            "action_items": [],
            "risks": [],
            "has_transcript": True,
            "persisted": True,
        }

    _patch_summarize(monkeypatch, fake_summarize)

    result = await meetings_tools.review_meeting("meeting-1", force=False)

    assert captured["force"] is False
    assert result["persisted"] is True


@pytest.mark.asyncio
async def test_review_meeting_propagates_failed_persistence(monkeypatch):
    """A summary whose writeback failed must surface persisted=False, not a hardcoded True."""

    async def fake_summarize(meeting_id, *, force):
        return {
            "meeting_id": meeting_id,
            "summary": "Generated but not saved.",
            "action_items": [],
            "risks": [],
            "has_transcript": True,
            "persisted": False,
        }

    _patch_summarize(monkeypatch, fake_summarize)

    result = await meetings_tools.review_meeting("meeting-1")

    assert result["persisted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_attr", "expected_reason", "expected_has_transcript"),
    [
        ("TranscriptNotFoundError", "meeting_not_found", False),
        ("NoTranscriptError", "no_transcript", False),
        ("TranscriptPendingError", "transcript_pending", False),
        ("TranscriptSummaryValidationError", "generation_failed", True),
        ("TranscriptSummaryExecutionError", "generation_failed", True),
    ],
)
async def test_review_meeting_maps_errors_to_reasons(monkeypatch, error_attr, expected_reason, expected_has_transcript):
    fake_module = _patch_summarize(monkeypatch, None)
    error_cls = getattr(fake_module, error_attr)

    async def fake_summarize(meeting_id, *, force):
        raise error_cls("boom")

    fake_module.summarize_transcript = fake_summarize

    result = await meetings_tools.review_meeting("meeting-1")

    assert result["reason"] == expected_reason
    assert result["has_transcript"] is expected_has_transcript
    assert result["summary"] is None
    assert result["action_items"] == []
    assert result["risks"] == []
    assert "persisted" not in result


@pytest.mark.asyncio
async def test_review_meeting_rejects_padded_meeting_id(monkeypatch):
    async def fake_summarize(meeting_id, *, force):  # pragma: no cover - must not run
        raise AssertionError("summarize_transcript must not run for invalid id")

    _patch_summarize(monkeypatch, fake_summarize)

    with pytest.raises(ToolError):
        await meetings_tools.review_meeting(" padded ")


# ---------- Registration ----------


def test_review_meeting_registered_for_meetings_agent():
    tool = tool_registry.get_tool("review_meeting")
    assert tool is not None
    assert "MeetingsAgent" in tool_registry._tool_target_agents["review_meeting"]
