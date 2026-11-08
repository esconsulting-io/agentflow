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
    name=CUSTOM_ARTIFACT_DRAFT_TYPE,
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
    agent=["ArtifactAuthorAgent", "MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Custom artifact draft", "subtitle": None, "details": None, "preview": ""}

    if "render_spec" in content:
        sections = content["render_spec"]["sections"]
        fields = sum(len(section["fields"]) for section in sections)
        return {
            "title": "Custom artifact draft",
            "subtitle": f"{fields} fields",
            "details": None,
            "preview": [section["title"] for section in sections[:5]],
        }

    mdx_source = content["mdx"]["source"]
    surface = mdx_source.splitlines()[0].removeprefix("@surface ").split()[0]
    return {
        "title": "Custom artifact draft",
        "subtitle": f"A2MDX surface: {surface}",
        "details": None,
        "preview": mdx_source[:400],
    }
