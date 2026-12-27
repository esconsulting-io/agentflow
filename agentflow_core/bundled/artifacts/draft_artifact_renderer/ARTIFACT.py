from __future__ import annotations

from typing import Any

from agentflow_core.artifacts import StateAction, artifact
from agentflow_core.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_DRAFT_TYPE,
    CustomArtifactDefinition,
    CustomArtifactDraftState,
)


@artifact(
    required_skills=("artifact-authoring",),
    name=CUSTOM_ARTIFACT_DRAFT_TYPE,
    label="Artifact draft",
    icon="ui-card",
    description="A reviewable, editable artifact definition awaiting creation.",
    content_schema=CustomArtifactDefinition,
    state_schema=CustomArtifactDraftState,
    actions={
        "discarded": StateAction(timestamp_key="discarded_at"),
        "saved": StateAction(timestamp_key="saved_at"),
    },
    requires_review=True,
    review_resolves_on=["saved", "discarded"],
    in_progress_status="Drafting",
    supports_streaming=False,
    auto_open="on_output",
    display_mode="panel",
    server_managed_state_keys=("discarded_at", "saved", "saved_at", "saved_artifact_id"),
    agent=["ResourceAuthorAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Artifact draft", "subtitle": None, "details": None, "preview": ""}

    if "render_spec" in content:
        sections = content["render_spec"]["sections"]
        fields = sum(len(section["fields"]) for section in sections)
        return {
            "title": "Artifact draft",
            "subtitle": f"{fields} fields",
            "details": None,
            "preview": [section["title"] for section in sections[:5]],
        }

    mdx_source = content["mdx"]["source"]
    surface = mdx_source.splitlines()[0].removeprefix("@surface ").split()[0]
    return {
        "title": "Artifact draft",
        "subtitle": f"A2MDX surface: {surface}",
        "details": None,
        "preview": mdx_source[:400],
    }
