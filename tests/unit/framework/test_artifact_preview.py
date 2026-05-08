"""Unit tests for the standardized artifact ``preview`` shape.

Two layers of coverage:

1. ``validate_preview`` fails loud on malformed shapes (missing title,
   non-string title, non-dict return).
2. Every registered framework artifact declares a summarizer that
   produces a preview with a non-empty ``title`` when given minimal
   content. This catches registration drift at unit-test time — if a new
   artifact ships without ``title`` in its summary, this fails loudly
   rather than rendering a blank chip at runtime.
"""

from __future__ import annotations

import pytest

from framework.artifacts import compute_artifact_preview, validate_preview
from framework.artifacts.defaults import _DEFAULTS, load_artifact_defaults

# Load framework artifact defaults at import time so ``_DEFAULTS`` is populated
# before ``@pytest.mark.parametrize`` evaluates its list below.
load_artifact_defaults()

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_validate_preview_accepts_well_formed():
    result = validate_preview("x", {"title": "Hello", "subtitle": "World", "extra": 1})
    assert result["title"] == "Hello"
    assert result["subtitle"] == "World"
    assert result["extra"] == 1


def test_validate_preview_rejects_non_dict():
    with pytest.raises(TypeError, match="must return a dict"):
        validate_preview("x", "just a string")


def test_validate_preview_rejects_missing_title():
    with pytest.raises(ValueError, match="non-empty 'title' string"):
        validate_preview("x", {"subtitle": "No title here"})


def test_validate_preview_rejects_non_string_title():
    with pytest.raises(ValueError, match="non-empty 'title' string"):
        validate_preview("x", {"title": 42})


def test_validate_preview_rejects_empty_title():
    with pytest.raises(ValueError, match="non-empty 'title' string"):
        validate_preview("x", {"title": "   "})


def test_compute_artifact_preview_returns_none_for_unknown_type():
    # Unknown types short-circuit to None regardless of content shape — never
    # passed through validate_preview, so non-empty content can't accidentally
    # raise.
    assert compute_artifact_preview("unknown_type_xyz", {}) is None
    assert compute_artifact_preview("unknown_type_xyz", {"foo": "bar"}) is None


_MINIMAL_CONTENT_BY_TYPE: dict[str, dict] = {
    # Minimum fields each summarizer reads. Keep this fixture hand-maintained
    # rather than introspecting the summarizer — the point is to verify each
    # artifact's preview survives realistic content.
    "draft_email": {"to": "a@b.com", "subject": "Hi", "body": "body"},
    "draft_meeting_invite": {
        "name": "Kickoff",
        "startDateTime": "2026-01-01T00:00:00Z",
        "endDateTime": "2026-01-01T01:00:00Z",
    },
    "draft_slack_message": {"channel": "#general", "text": "hello"},
    "draft_task": {"name": "Follow up"},
    "draft_scheduled_task": {
        "name": "Weekly review",
        "scheduleKind": "RECURRING",
        "schedule": "0 9 * * 1",
    },
    "draft_agent_automation": {
        "name": "Daily summary",
        "instructions": "Summarize my day.",
        "schedule": "0 8 * * 1-5",
        "timezone": "America/New_York",
    },
    "draft_plan": {"title": "My plan", "steps": [{"content": "step 1"}]},
    "report": {"title": "Report title", "content": "# heading"},
    "account_summary": {"account_name": "Acme", "summary": "..."},
    "account_health": {"risk_level": "low", "health_score": 80},
    "account_recommendations": {"recommendations": [{"title": "rec", "type": "t"}]},
    "company_news": {"company_name": "Acme", "summary": "news"},
    "churn_likelihood": {"risk_band": "low", "churn_score": 12},
    "calendar": {"meetings": []},
    "records_table": {"object_type": "accounts", "records": []},
    "warehouse_query_result": {"records": [{"account": "Acme", "amount": 42}], "fields": ["account", "amount"]},
    "jedi_council_debate": {"question": "Should we?", "cast": [], "turns": []},
    "magazine": {"title": "Quarterly Magazine", "html": "<!doctype html><html><body>Highlights</body></html>"},
    "slack_channel_history": {"messages": []},
    "slack_thread_history": {"messages": []},
    "account_activity_timeline": {"items": [], "total": 0},
    "contact_activity_timeline": {"items": [], "total": 0},
    "opportunity_activity_timeline": {"items": [], "total": 0},
    "tasks_table": {"taskUuids": ["t-1"], "title": "My tasks"},
}


@pytest.mark.parametrize(
    "artifact_type",
    sorted(t for t in _MINIMAL_CONTENT_BY_TYPE if t in _DEFAULTS),
)
def test_every_registered_artifact_produces_valid_preview(artifact_type: str):
    """Contract test: every framework-registered artifact summarizer returns
    a preview dict with a non-empty ``title`` when given minimal content."""
    content = _MINIMAL_CONTENT_BY_TYPE[artifact_type]
    preview = compute_artifact_preview(artifact_type, content)
    assert preview is not None, f"{artifact_type!r} summarizer returned falsy for minimal content"
    assert "title" in preview
    assert isinstance(preview["title"], str) and preview["title"].strip()


@pytest.mark.parametrize("artifact_type", sorted(_DEFAULTS.keys()))
def test_every_registered_artifact_handles_empty_content(artifact_type: str):
    """Empty-content contract: feeding ``{}`` to every summarizer must still
    produce a valid preview. This is where ``draft_email``'s former "To ?"
    dead-branch would have surfaced; an always-truthy placeholder like
    ``title="?"`` technically satisfies ``validate_preview`` but is still
    an anti-pattern the summarizer author should notice here.
    """
    preview = compute_artifact_preview(artifact_type, {})
    assert preview is not None, f"{artifact_type!r} summarizer returned falsy for empty content"
    assert "title" in preview
    assert isinstance(preview["title"], str) and preview["title"].strip()


def test_draft_agent_automation_preview_accepts_snake_case_run_immediately():
    preview = compute_artifact_preview(
        "draft_agent_automation",
        {
            "name": "Daily summary",
            "instructions": "Summarize my day.",
            "schedule": "0 8 * * *",
            "timezone": "America/New_York",
            "run_immediately": True,
        },
    )

    assert preview is not None
    assert preview["run_immediately"] is True


def test_records_table_preview_infers_object_type_from_records():
    preview = compute_artifact_preview(
        "records_table",
        {
            "records": [
                {
                    "id": "acct-nvidia",
                    "object_type": "accounts",
                    "display_name": "NVIDIA",
                }
            ],
            "count": 1,
        },
    )

    assert preview is not None
    assert preview["object_type"] == "accounts"
    assert preview["title"] == "Accounts records"
    assert preview["subtitle"] == "1 total"


def test_tasks_table_preview_accepts_cached_list_tasks_shape():
    preview = compute_artifact_preview(
        "tasks_table",
        {
            "title": "Renewal tasks",
            "tasks": {
                "data": [
                    {"uuid": "task-1", "name": "Follow up"},
                    {"uuid": " task-2 ", "name": "Prep renewal"},
                    {"uuid": "", "name": "Skip blank"},
                ]
            },
        },
    )

    assert preview is not None
    assert preview["title"] == "Renewal tasks"
    assert preview["subtitle"] == "2 tasks"
    assert preview["task_uuids"] == ["task-1", "task-2"]


def test_tasks_table_preview_accepts_cached_task_uuid_summary_shape():
    preview = compute_artifact_preview(
        "tasks_table",
        {
            "title": "Saved tasks",
            "task_uuids": ["task-1", " task-2 ", ""],
        },
    )

    assert preview is not None
    assert preview["title"] == "Saved tasks"
    assert preview["subtitle"] == "2 tasks"
    assert preview["task_uuids"] == ["task-1", "task-2"]


def test_every_registered_artifact_is_covered_by_this_test():
    """Meta-contract: if you add a new artifact and forget to add minimal
    content for it here, this test tells you to."""
    registered = set(_DEFAULTS.keys())
    covered = set(_MINIMAL_CONTENT_BY_TYPE.keys())
    uncovered = registered - covered
    assert not uncovered, (
        f"New artifact(s) {sorted(uncovered)!r} have no entry in "
        "_MINIMAL_CONTENT_BY_TYPE. Add one so the preview contract test runs."
    )
