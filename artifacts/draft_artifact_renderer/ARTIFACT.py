from __future__ import annotations

from typing import Any

from framework.artifacts import StateAction, artifact
from framework.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_DRAFT_TYPE,
    CustomArtifactDraftContent,
    CustomArtifactDraftState,
)


@artifact(
    required_skills=("artifact-authoring",),
    required_by_skills=("artifact-authoring",),
    artifact_type=CUSTOM_ARTIFACT_DRAFT_TYPE,
    label="Custom artifact draft",
    icon="ui-card",
    description="A reviewable MDX custom artifact definition created from Settings before the artifact is saved.",
    content_schema=CustomArtifactDraftContent,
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
    agent=["ArtifactAuthorAgent", "ResourceAuthorAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Custom artifact draft", "subtitle": None, "details": None}

    if "render_spec" in content:
        fields = sum(len(section["fields"]) for section in content["render_spec"]["sections"])
        return {
            "title": "Custom artifact draft",
            "subtitle": f"{fields} fields",
            "details": None,
        }

    mdx_source = content["mdx"]["source"]
    surface = mdx_source.splitlines()[0].removeprefix("@surface ").split()[0]
    return {
        "title": "Custom artifact draft",
        "subtitle": f"A2MDX surface: {surface}",
        "details": None,
    }
