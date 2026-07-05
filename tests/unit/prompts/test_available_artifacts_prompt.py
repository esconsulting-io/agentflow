from __future__ import annotations

import pytest

from framework.artifacts import Artifact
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
