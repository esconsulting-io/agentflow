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
from framework.artifacts.summarizers import _SUMMARIZERS
from tests.fixtures.artifact_contracts import MINIMAL_CONTENT_BY_TYPE

# Load framework artifact defaults at import time so ``_DEFAULTS`` is populated
# before ``@pytest.mark.parametrize`` evaluates its list below.
load_artifact_defaults()


def _artifact_types_with_summarizers() -> list[str]:
    """Artifact types that currently have a registered summarizer."""
    return sorted(artifact_type for artifact_type in _DEFAULTS if artifact_type in _SUMMARIZERS)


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


def test_compute_artifact_preview_raises_on_non_dict_content_for_registered_type():
    # Corrupt (non-dict) content for a registered type must surface loudly
    # rather than silently coercing to an empty, misleading preview.
    for bad_content in ([{"foo": "bar"}], "corrupt", 42, None):
        with pytest.raises(TypeError, match="must be a dict to summarize"):
            compute_artifact_preview("account_health", bad_content)


@pytest.mark.parametrize(
    "artifact_type",
    sorted(t for t in MINIMAL_CONTENT_BY_TYPE if t in _DEFAULTS),
)
def test_every_registered_artifact_produces_valid_preview(artifact_type: str):
    """Contract test: every framework-registered artifact summarizer returns
    a preview dict with a non-empty ``title`` when given minimal content."""
    content = MINIMAL_CONTENT_BY_TYPE[artifact_type]
    preview = compute_artifact_preview(artifact_type, content)
    assert preview is not None, f"{artifact_type!r} summarizer returned falsy for minimal content"
    assert "title" in preview
    assert isinstance(preview["title"], str) and preview["title"].strip()


@pytest.mark.parametrize("artifact_type", _artifact_types_with_summarizers())
def test_every_registered_artifact_handles_empty_content(artifact_type: str):
    """Empty-content contract: feeding ``{}`` to every summarizer must still
    produce a valid preview. This is where ``draft_email``'s former "To ?"
    dead-branch would have surfaced; an always-truthy placeholder like
    ``title="?"`` technically satisfies ``validate_preview`` but is still
    an anti-pattern the summarizer author should notice here.

    Demo-only artifacts (for example ``atscale_cube_overview``) register and
    unregister during other unit tests; skip when a type lost its summarizer.
    """
    if artifact_type not in _SUMMARIZERS:
        pytest.skip(f"Summarizer for {artifact_type!r} is not registered in this test session")
    preview = compute_artifact_preview(artifact_type, {})
    assert preview is not None, f"{artifact_type!r} summarizer returned falsy for empty content"
    assert "title" in preview
    assert isinstance(preview["title"], str) and preview["title"].strip()


@pytest.mark.parametrize(
    "content",
    [
        {"operation": "update"},
        {"operation": "update", "object_type": "accounts", "records": []},
        {"operation": "update", "object_type": "accounts", "records": [{"record_id": "acct-1"}]},
    ],
)
def test_crm_batch_change_preview_waits_for_complete_summary_fields(content: dict) -> None:
    preview = compute_artifact_preview("crm_batch_change", content)

    assert preview == {"title": "Batch CRM update", "subtitle": "Review required"}


def test_account_health_preview_includes_agent_context_details():
    content = {
        "account_id": "acct_123",
        "risk_level": "high",
        "health_score": 31,
        "assessment": "Adoption has dropped and renewal sentiment is negative.",
        "signals": [
            {"name": "Usage", "value": "Down 22%", "status": "negative"},
            {"name": "Exec engagement", "value": "No sponsor activity", "status": "warning"},
        ],
        "risk_factors": [
            {"label": "Renewal in 30 days with no mutual plan", "severity": "high"},
            {"label": "Support escalations increased", "severity": "medium"},
        ],
        "generated_at": "2026-05-07T12:00:00Z",
    }

    preview = compute_artifact_preview("account_health", content)

    assert preview is not None
    assert preview["title"] == "Account Health"
    assert preview["subtitle"] == "high risk · score 31"
    assert preview["assessment"] == content["assessment"]
    assert preview["signals"] == content["signals"]
    assert preview["risk_factors"] == content["risk_factors"]
    assert preview["generated_at"] == content["generated_at"]
    assert preview["signal_count"] == 2
    assert preview["risk_factor_count"] == 2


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
    covered = set(MINIMAL_CONTENT_BY_TYPE.keys())
    uncovered = registered - covered
    assert not uncovered, (
        f"New artifact(s) {sorted(uncovered)!r} have no entry in "
        "_MINIMAL_CONTENT_BY_TYPE. Add one so the preview contract test runs."
    )
