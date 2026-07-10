from __future__ import annotations

import pytest

from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.specs import get_content_edit_action, get_content_schema

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]

# Resolve the artifact contract through discovery rather than importing
# artifacts.draft_linear_issue.ARTIFACT directly: a direct import creates a
# second module object and trips the duplicate-registration guard whenever
# discovery has already loaded the type in the same process.
assert get_artifact_default("draft_linear_issue") is not None
DraftLinearIssueContent = get_content_schema("draft_linear_issue")
assert DraftLinearIssueContent is not None
describe_user_linear_issue_edit = get_content_edit_action("draft_linear_issue").summarizer


def test_linear_issue_content_keeps_optional_fields_optional() -> None:
    content = DraftLinearIssueContent.model_validate({"version": 1, "title": "Improve renewal view"})

    assert content.title == "Improve renewal view"
    assert content.team is None
    assert content.assignee is None
    assert content.project is None
    assert content.labels == []


def test_linear_issue_edit_delta_names_changed_fields_only() -> None:
    previous = {"version": 1, "title": "Old title", "priority": "none", "labels": []}
    updated = {"version": 1, "title": "New title", "priority": "high", "labels": []}

    assert describe_user_linear_issue_edit(previous, updated) == (
        "User edited Linear issue draft: title: Old title -> New title; priority: none -> high"
    )


def test_linear_issue_edit_delta_ignores_equivalent_content() -> None:
    content = {"version": 1, "title": "Stable title", "priority": "medium", "labels": []}

    assert describe_user_linear_issue_edit(content, dict(content)) is None
