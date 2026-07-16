from __future__ import annotations

from typing import Any

from framework.artifacts import StateAction, artifact
from framework.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_DRAFT_TYPE,
    CustomArtifactDefinition,
    CustomArtifactDraftState,
)


@artifact(
    artifact_type=CUSTOM_ARTIFACT_DRAFT_TYPE,
    label="Custom artifact draft",
    icon="ui-card",
    description="A reviewable custom artifact definition created from Settings before the artifact is saved.",
    content_schema=CustomArtifactDefinition,
    state_schema=CustomArtifactDraftState,
    actions={
        "saved": StateAction(timestamp_key="saved_at"),
        "discarded": StateAction(timestamp_key="discarded_at"),
    },
    requires_review=True,
    review_resolves_on=["saved", "discarded"],
    in_progress_status="Designing",
    supports_streaming=False,
    auto_open="on_output",
    display_mode="panel",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Custom artifact draft", "subtitle": None, "details": None}

    return {
        "title": "Custom artifact draft",
        "subtitle": f"{len(content['render_spec']['fields'])} fields",
        "details": None,
    }
