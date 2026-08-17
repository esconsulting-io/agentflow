from __future__ import annotations

import pytest

from framework.artifacts import Artifact
from framework.prompts.block_registry import PromptBlockEmpty
from framework.prompts.resource_catalogs import render_artifact_catalog

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _artifact(name: str, description: str) -> Artifact:
    return Artifact(
        id=f"artifact-{name}-id",
        name=name,
        description=description,
        label=name.replace("_", " ").title(),
        icon="file-text",
        body="",
        default_status="Complete",
        in_progress_status="",
    )


def test_available_artifacts_renders_catalog_without_teaching_body() -> None:
    rendered = render_artifact_catalog(
        [
            Artifact(
                id="artifact-report-id",
                name="report",
                description="Use when the user needs a polished report.",
                label="Report",
                icon="file-text",
                body="<report><title>Full teaching contract</title></report>",
                default_status="Draft",
                in_progress_status="Generating",
            )
        ]
    )

    assert "<available_artifacts>" in rendered
    assert "<name>report</name>" in rendered
    assert "<label>Report</label>" not in rendered
    assert "<description>Use when the user needs a polished report.</description>" in rendered
    assert "load_artifact_spec" in rendered
    assert "Before emitting any authored-XML type" in rendered
    assert "never infer its tag body from the summary" in rendered
    assert "authored-XML types" in rendered
    assert "ref tag" in rendered
    assert "artifact-report-id" not in rendered
    assert "Full teaching contract" not in rendered
    assert "CDATA" not in rendered


def test_available_artifacts_escapes_summary_markup() -> None:
    rendered = render_artifact_catalog([_artifact("records_table", "Rows & <records> table.")])

    assert "Rows &amp; &lt;records&gt; table." in rendered


def test_available_artifacts_omits_tool_imperative_and_dormant_artifacts() -> None:
    rendered = render_artifact_catalog(
        [
            _artifact("report", "Use when the user needs a polished report."),
            _artifact("draft_plan", "Produced by the planning tool."),
            _artifact("model_council", "Produced by the Model Council tool."),
            _artifact("model_election", "Produced by the Model Election tool."),
            _artifact("podcast_episode", "Produced by the podcast tool."),
            _artifact("python_execution_result", "Dormant preview contract."),
        ]
    )

    assert "<name>report</name>" in rendered
    for hidden_name in (
        "draft_plan",
        "model_council",
        "model_election",
        "podcast_episode",
        "python_execution_result",
    ):
        assert hidden_name not in rendered


def test_available_artifacts_raises_empty_when_only_hidden_artifacts() -> None:
    with pytest.raises(PromptBlockEmpty):
        render_artifact_catalog([_artifact("model_election", "Produced by the Model Election tool.")])
