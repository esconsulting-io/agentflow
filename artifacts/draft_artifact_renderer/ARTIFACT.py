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
    },
    requires_review=True,
    review_resolves_on=["saved"],
    in_progress_status="Designing",
    supports_streaming=False,
    auto_open="on_output",
    display_mode="panel",
    server_managed_state_keys=("saved", "saved_at", "saved_artifact_id"),
    new_agent_order=20,
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Custom artifact draft", "subtitle": None, "details": None}

    return {
        "title": "Custom artifact draft",
        "subtitle": f"{sum(len(section['fields']) for section in content['render_spec']['sections'])} fields",
        "details": None,
    }
