from __future__ import annotations

import pytest

from framework.artifacts import Artifact
from framework.prompts.block_registry import PromptBlockEmpty
from prompts.dynamic.available_artifacts.PROMPT import _render_xml

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_available_artifacts_renders_catalog_without_teaching_body() -> None:
    rendered = _render_xml(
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
    assert "<label>Report</label>" in rendered
    assert "<description>Use when the user needs a polished report.</description>" in rendered
    assert "load_artifact_spec" in rendered
    assert "artifact-report-id" not in rendered
    assert "Full teaching contract" not in rendered
    assert "CDATA" not in rendered


def test_available_artifacts_omits_tool_imperative_and_dormant_artifacts() -> None:
    rendered = _render_xml(
        [
            Artifact(
                id="artifact-report-id",
                name="report",
                description="Use when the user needs a polished report.",
                label="Report",
                icon="file-text",
                body="",
                default_status="Draft",
                in_progress_status="Generating",
            ),
            Artifact(
                id="artifact-council-id",
                name="model_council",
                description="Produced by the Model Council tool.",
                label="Model Council",
                icon="chats",
                body="",
                default_status="Complete",
                in_progress_status="Deliberating",
            ),
            Artifact(
                id="artifact-python-id",
                name="python_execution_result",
                description="Dormant preview contract.",
                label="Python Result",
                icon="code",
                body="",
                default_status="Complete",
                in_progress_status="Running",
            ),
        ]
    )

    assert "<name>report</name>" in rendered
    assert "model_council" not in rendered
    assert "python_execution_result" not in rendered


def test_available_artifacts_raises_empty_when_only_hidden_artifacts() -> None:
    with pytest.raises(PromptBlockEmpty):
        _render_xml(
            [
                Artifact(
                    id="artifact-election-id",
                    name="model_election",
                    description="Produced by the Model Election tool.",
                    label="Model Election",
                    icon="check",
                    body="",
                    default_status="Complete",
                    in_progress_status="Voting",
                )
            ]
        )
