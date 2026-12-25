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

from agentflow_core.artifacts import compute_artifact_preview, validate_preview
from agentflow_core.artifacts.defaults import _DEFAULTS, load_artifact_defaults
from agentflow_core.artifacts.summarizers import _SUMMARIZERS
from tests.fixtures.artifact_contracts import MINIMAL_CONTENT_BY_TYPE

# These restored summaries expose excerpts under the common ``preview`` key.
# Report and newer image/file types keep their later-authored presentation keys.
_COMMON_PREVIEW_ARTIFACTS = {
    "draft_artifact_renderer",
    "draft_email",
    "draft_plan",
    "draft_skill",
    "draft_tool",
    "draft_agent",
    "draft_guardrail",
    "draft_knowledge_base",
    "html_canvas",
    "magazine",
    "model_council",
    "motion_html_canvas",
    "podcast_episode",
}

# Load framework artifact defaults at import time so ``_DEFAULTS`` is populated
# before ``@pytest.mark.parametrize`` evaluates its list below.
load_artifact_defaults()


def _registered_summarizer_contracts():
    """Capture each discovered summarizer callable before test-order mutations."""
    return [
        pytest.param(artifact_type, _SUMMARIZERS[artifact_type], id=artifact_type)
        for artifact_type in sorted(_DEFAULTS)
        if artifact_type in _SUMMARIZERS
    ]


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
            compute_artifact_preview("draft_tool", bad_content)


def test_draft_tool_preview_surfaces_partial_content():
    with pytest.raises(KeyError, match="name"):
        compute_artifact_preview("draft_tool", {"description": "missing name"})


def test_saved_file_preview_preserves_the_download_filename():
    content = {**MINIMAL_CONTENT_BY_TYPE["saved_file"], "name": "Café, Québec — evidence.pdf"}
    assert compute_artifact_preview("saved_file", content) == {
        "title": "Café, Québec — evidence.pdf",
        "subtitle": None,
    }


def test_report_preview_marks_omitted_text_in_both_excerpt_sizes():
    preview = compute_artifact_preview("report", {"title": "Long review", "content": "**Readiness 68%.** " * 30})
    assert preview["subtitle"].startswith("Readiness 68%. ")
    assert preview["subtitle"].endswith("…")
    assert len(preview["subtitle"]) <= 80
    assert preview["content_preview"].startswith("Readiness 68%. ")
    assert preview["content_preview"].endswith("…")
    assert len(preview["content_preview"]) <= 200


def test_report_preview_uses_visible_markdown_text_without_changing_literal_values():
    body = (
        "# Review\n\nReadiness **0%** for [Café, Québec](https://example.com/" + "a" * 500 + ").\n\n"
        "`snake_case` and \\*literal\\*.\n\n![東京](data:image/png;base64,AA==)\n\n"
        '```chart\n{"type":"bar","series":[1]}\n```\n'
    )
    preview = compute_artifact_preview("report", {"title": "Decision QA", "content": body})
    assert preview == {
        "title": "Decision QA",
        "subtitle": "Review Readiness 0% for Café, Québec. snake_case and *literal*. 東京",
        "content_preview": "Review Readiness 0% for Café, Québec. snake_case and *literal*. 東京",
    }


@pytest.mark.parametrize(
    "artifact_type",
    sorted(t for t in MINIMAL_CONTENT_BY_TYPE if t in _DEFAULTS),
)
def test_every_registered_artifact_produces_valid_preview(artifact_type: str):
    """Contract test: every framework-registered artifact summarizer returns
    a preview dict with a non-empty ``title`` when given minimal content."""
    from agentflow_core.artifacts.inline_visuals import VisualModel
    from agentflow_core.artifacts.specs import (
        ArtifactContentValidationError,
        get_content_schema,
        normalize_artifact_content,
    )

    content = MINIMAL_CONTENT_BY_TYPE[artifact_type]
    schema = get_content_schema(artifact_type)
    if schema is not None and issubclass(schema, VisualModel):
        content = normalize_artifact_content(artifact_type, content)
    if artifact_type == "chart":
        for invalid in (
            {"title": "   "},
            {"unit": ""},
            {"categories": [" "]},
            {"series": [{"name": " ", "type": "bar", "data": [1, 2]}]},
            {"series": [{"name": "Missing", "type": "line", "data": [None, None]}]},
            {"series": [{"name": "Unsafe", "type": "line", "data": [9_007_199_254_740_992, 1]}]},
        ):
            with pytest.raises(ArtifactContentValidationError):
                normalize_artifact_content(artifact_type, {**content, **invalid})
    if artifact_type in {"sparkline", "kpi_card"}:
        huge_value = (
            {"values": [10**400]} if artifact_type == "sparkline" else {"kpis": [{"title": "Count", "value": 10**400}]}
        )
        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content(artifact_type, huge_value)
    if artifact_type == "table":
        from copy import deepcopy

        no_columns = {key: value for key, value in content.items() if key != "columns"}
        templated_row_key = {**content, "row_key": "{{/rows}}"}
        too_many = deepcopy(content)
        too_many["dataset"]["rows"] = [{"name": f"Row {index}", "count": index} for index in range(2001)]
        too_many["dataset"]["total_rows"] = 2001
        for invalid in (no_columns, templated_row_key, too_many):
            with pytest.raises(ArtifactContentValidationError):
                normalize_artifact_content(artifact_type, invalid)
        # The identical complete source is supported when genuinely snapshotted from a ref.
        too_many["dataset"]["source"] = {
            "cache_id": "cr_0123456789ab",
            "tool_name": "records",
            "tool_call_id": "call_rows",
        }
        assert len(normalize_artifact_content(artifact_type, too_many)["dataset"]["rows"]) == 2001
    preview = compute_artifact_preview(artifact_type, content)
    assert preview is not None, f"{artifact_type!r} summarizer returned falsy for minimal content"
    assert "title" in preview
    assert isinstance(preview["title"], str) and preview["title"].strip()
    if artifact_type in _COMMON_PREVIEW_ARTIFACTS:
        assert "preview" in preview
        if artifact_type != "model_council":
            assert preview["preview"]


@pytest.mark.parametrize(("artifact_type", "summarizer"), _registered_summarizer_contracts())
def test_every_registered_artifact_handles_empty_content(artifact_type: str, summarizer, monkeypatch):
    """Empty-content contract: feeding ``{}`` to every summarizer must still
    produce a valid preview. This is where ``draft_email``'s former "To ?"
    dead-branch would have surfaced; an always-truthy placeholder like
    ``title="?"`` technically satisfies ``validate_preview`` but is still
    an anti-pattern the summarizer author should notice here.

    Each parametrized case owns the exact callable captured during collection,
    so another test cannot turn the contract into a runtime skip by mutating
    the process-global registry.
    """
    monkeypatch.setitem(_SUMMARIZERS, artifact_type, summarizer)
    preview = compute_artifact_preview(artifact_type, {})
    assert preview is not None, f"{artifact_type!r} summarizer returned falsy for empty content"
    assert "title" in preview
    assert isinstance(preview["title"], str) and preview["title"].strip()
    if artifact_type in _COMMON_PREVIEW_ARTIFACTS:
        assert "preview" in preview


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
